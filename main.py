"""Universal Power Washing: the website and its Flask routes.

Customers browse services, send work requests, track and pay for them.
The admin reviews requests, sets prices, and manages photos, expenses and complaints.
Data lives in Firestore (see firebase_config.py); settings come from .env.
"""
import hashlib
import hmac
import io
import json
import os
import re
import secrets
from datetime import date, datetime, timezone
from functools import wraps

import stripe
from dotenv import load_dotenv
from firebase_admin import firestore
from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for
from google.api_core.exceptions import AlreadyExists, GoogleAPICallError
from PIL import Image, ImageOps
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

from email_notifications import (  # noqa: E402  (reads settings loaded above)
    send_new_complaint_email,
    send_new_request_email,
    send_request_status_email,
)
from firebase_config import db  # noqa: E402

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
app.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024  # reject uploads over 20 MB

CUSTOMERS = db.collection('Customer')
WORK_REQUESTS = db.collection('WorkRequests')
COMPLAINTS = db.collection('Complaints')
SERVICE_PHOTOS = db.collection('ServicePhotos')
EXPENSES = db.collection('Expenses')

EMAIL_PATTERN = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
AMOUNT_PATTERN = re.compile(r'^\d+(\.\d{1,2})?$')
MAX_AMOUNT_CENTS = 100_000_000      # $1,000,000
MAX_PHOTO_BYTES = 900 * 1024        # a Firestore document holds at most 1 MB
ALLOWED_PHOTO_FORMATS = {'JPEG', 'PNG', 'WEBP'}

# One entry per service page. The key is the page address: /services/<key>
SERVICES = {
    'powerwashing': {
        'name': 'Powerwashing',
        'icon': 'spray',
        'tagline': 'Clean surfaces, inside and out.',
        'tags': 'Residential · Commercial',
        'description': 'Driveways, siding, decks, patios, and more. We blast away dirt, '
                       'mold, and grime so your property looks like new.',
    },
    'yard-clean-up': {
        'name': 'Yard Clean Up',
        'icon': 'leaf',
        'tagline': 'Yard cleanup and maintenance made easy.',
        'tags': 'Hedge Trimming · Garden Cleanups · Gutter Cleaning',
        'description': 'From overgrown hedges to leaf-filled gutters, we get your yard back in shape.',
    },
    'junk-removal': {
        'name': 'Junk Removal',
        'icon': 'truck',
        'tagline': 'Fast, reliable junk removal.',
        'tags': 'Bulk Pickup · Dump Trailer Delivery',
        'description': 'Old furniture, yard debris, or a full clean-out. '
                       'We haul it away so you do not have to.',
    },
    'home-improvement': {
        'name': 'Home Improvement',
        'icon': 'house',
        'tagline': 'Painting, cleaning, and maintenance to keep your home looking its best.',
        'tags': 'Carpet Shampooing · Steam Cleaning · Painting · Maintenance',
        'description': 'Fresh paint, clean carpets, and the small fixes that make a home feel cared for.',
    },
}
SERVICE_NAMES = [service['name'] for service in SERVICES.values()]

# Fields of a work request that the customer (and admin) may edit.
CUSTOMER_EDITABLE_FIELDS = (
    'FirstName', 'LastName', 'PhoneNumber', 'Email', 'Address',
    'City', 'State', 'ZipCode', 'PreferredDate', 'Service', 'Description'
)
# Once a job is approved, these are agreed with the business and stay fixed.
LOCKED_WHEN_APPROVED = ('Service', 'PreferredDate')
CUSTOMER_STATUS_LABELS = {'Pending': 'Pending', 'Accepted': 'Approved', 'Denied': 'Denied'}


# ==============================
# SHARED HELPERS
# ==============================

def requires(role, message='You must be logged in as an admin.'):
    """Route decorator: send anyone who isn't signed in with this role to the login page."""
    def decorate(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            if session.get('role') != role or (role == 'customer' and not session.get('user_id')):
                flash(message)
                return redirect(url_for('login'))
            return view(*args, **kwargs)
        return guarded
    return decorate


def to_admin(anchor=''):
    return redirect(url_for('admin_dashboard') + anchor)


def to_requests(request_id=None):
    """Back to My requests, with one request open if given."""
    return redirect(url_for('customer_dashboard', selected=request_id))


def first_problem(checks):
    """The message of the first (failed, message) pair that failed, or None."""
    return next((message for failed, message in checks if failed), None)


def created_time(item):
    created = item.get('CreatedAt')
    return created.timestamp() if hasattr(created, 'timestamp') else 0


def newest_first(items):
    return sorted(items, key=created_time, reverse=True)


def read_all(query, id_field):
    """Every document of a query as a dict, with its ID saved under id_field."""
    return [dict(document.to_dict() or {}, **{id_field: document.id}) for document in query.stream()]


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def parse_amount_to_cents(text):
    """Turn '1,234.5' or '$12' into cents. Returns None if it is not a valid amount."""
    cleaned = (text or '').strip().replace('$', '').replace(',', '')
    if not AMOUNT_PATTERN.match(cleaned):
        return None
    dollars, _, cents = cleaned.partition('.')
    total = int(dollars) * 100 + int((cents + '00')[:2])
    return total if 0 < total <= MAX_AMOUNT_CENTS else None


def format_cents(cents):
    return '${:,.2f}'.format((cents or 0) / 100)


def friendly_date(value):
    """'2026-12-12' -> 'Sat, Dec 12' (adds the year when it isn't this year)."""
    day = as_date(value)
    if day is None:
        return value or ''
    label = day.strftime('%a, %b ') + str(day.day)
    return label if day.year == date.today().year else f'{label}, {day.year}'


app.jinja_env.filters['money'] = format_cents
app.jinja_env.filters['friendly_date'] = friendly_date
# The business's phone numbers, as printed on its logo.
app.jinja_env.globals['BUSINESS_PHONES'] = ('732-267-8812', '732-615-8559')


def signed_in_customer():
    """The signed-in customer's account, or None (signed out) if it no longer exists."""
    document = CUSTOMERS.document(str(session['user_id'])).get()
    if not document.exists:
        session.clear()
        flash('Customer account not found.')
        return None
    return dict(document.to_dict() or {}, CustomerID=document.id)


def own_request(request_id, user_id):
    """(reference, data) for the customer's own request, or (None, None).
    Someone else's request looks exactly like a missing one."""
    request_ref = WORK_REQUESTS.document(request_id)
    document = request_ref.get()
    work_request = (document.to_dict() or {}) if document.exists else None
    if work_request is None or str(work_request.get('CustomerID')) != str(user_id):
        return None, None
    return request_ref, work_request


# ==============================
# REQUEST STATUS RULES
# ==============================

def date_has_passed(work_request):
    preferred = as_date(work_request.get('PreferredDate'))
    return preferred is not None and preferred < date.today()


def is_request_completed(work_request):
    """Accepted jobs count as completed when marked so, or the day after their date."""
    return work_request.get('Status') == 'Accepted' and (
        bool(work_request.get('ManuallyCompleted')) or date_has_passed(work_request))


def is_request_overdue(work_request):
    """Pending requests become denied the day after their preferred date."""
    return work_request.get('Status', 'Pending') == 'Pending' and date_has_passed(work_request)


def mark_overdue_request_denied(request_ref, work_request):
    if not is_request_overdue(work_request):
        return False
    request_ref.update({'Status': 'Denied'})
    work_request['Status'] = 'Denied'
    if not send_request_status_email(work_request, 'Denied'):
        app.logger.error('Could not send overdue request denial email for %s.', request_ref.id)
    return True


# ==============================
# PUBLIC PAGES, SIGN IN AND REGISTER
# ==============================

@app.route('/')
def home():
    return render_template('home.html')


def find_customer_by_email(email):
    for document in CUSTOMERS.where('Email', '==', email).limit(1).stream():
        return dict(document.to_dict() or {}, CustomerID=document.id)
    return None


def firebase_admin_authenticated(email, password):
    """True if the email and password match a document in the Admin collection."""
    try:
        for document in db.collection('Admin').where('Email', '==', email).limit(1).stream():
            stored = (document.to_dict() or {}).get('Password', '')
            if not isinstance(stored, str):
                return False
            if stored.startswith(('scrypt:', 'pbkdf2:')):
                return check_password_hash(stored, password)
            return bool(stored) and hmac.compare_digest(stored.encode(), password.encode())
        return False
    except GoogleAPICallError as error:
        raise RuntimeError('Unable to check Firestore admin credentials.') from error


def start_customer_session(customer_id, first_name, last_name):
    session.clear()
    session.update(user_id=customer_id, role='customer', first_name=first_name, last_name=last_name)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        session.clear()
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''

        admin_unavailable = False
        try:
            if firebase_admin_authenticated(email, password):
                session.update(role='admin', first_name='Admin')
                return redirect(url_for('admin_dashboard'))
        except RuntimeError:
            app.logger.exception('Firebase admin login failed.')
            admin_unavailable = True

        customer = find_customer_by_email(email)
        if customer and check_password_hash(customer.get('Password', ''), password):
            start_customer_session(customer['CustomerID'], customer['FirstName'], customer['LastName'])
            return redirect(url_for('customer_dashboard'))

        if admin_unavailable:
            flash('Admin sign-in is temporarily unavailable.')
            return render_template('login.html'), 503
        flash('Incorrect email or password.')

    return render_template('login.html')


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'GET':
        return render_template('register.html')

    first_name = (request.form.get('first') or '').strip()
    last_name = (request.form.get('last') or '').strip()
    email = (request.form.get('email') or '').strip().lower()
    password = request.form.get('password') or ''

    error = first_problem([
        (not first_name or not last_name, 'First and last name are required.'),
        (len(first_name) > 25 or len(last_name) > 25, 'Names must be 25 characters or fewer.'),
        (not EMAIL_PATTERN.fullmatch(email), 'Please enter a valid email address.'),
        (len(email) > 50, 'Email must be 50 characters or fewer.'),
        (len(password) < 12, 'Password must be at least 12 characters long.'),
        (len(password) > 128, 'Password must be 128 characters or fewer.'),
        (password != (request.form.get('confirm_password') or ''), 'Passwords do not match.'),
    ])
    if error:
        return render_template('register.html', error=error)

    # The document ID comes from the email, so one email can only register once.
    customer_id = hashlib.sha256(email.encode('utf-8')).hexdigest()
    try:
        CUSTOMERS.document(customer_id).create({
            'CustomerID': customer_id, 'FirstName': first_name, 'LastName': last_name,
            'Email': email, 'Password': generate_password_hash(password),
            'PhoneNumber': None, 'Address': None, 'City': None, 'State': None, 'ZipCode': None,
        })
    except AlreadyExists:
        return render_template('register.html', error='An account with that email already exists.')
    except Exception:
        app.logger.exception('Firestore registration failed.')
        return render_template(
            'register.html', error='Registration is temporarily unavailable. Please try again.'), 503

    start_customer_session(customer_id, first_name, last_name)
    return redirect(url_for('customer_dashboard'))


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash('You have been signed out.', 'success')
    return redirect(url_for('home'))


# ==============================
# SERVICE PAGES AND WORK PHOTOS
# ==============================

def shrink_photo(uploaded_file):
    """Resize an upload to a JPEG that fits in Firestore. None if it isn't a supported image."""
    try:
        image = Image.open(uploaded_file.stream)
        if image.format not in ALLOWED_PHOTO_FORMATS:
            return None
        image = ImageOps.exif_transpose(image)  # keep phone photos upright
    except Exception:
        return None

    # JPEG has no transparency, so put transparent images on white.
    if image.mode in ('RGBA', 'LA', 'P'):
        image = image.convert('RGBA')
        background = Image.new('RGB', image.size, 'white')
        background.paste(image, mask=image.split()[-1])
        image = background
    else:
        image = image.convert('RGB')

    for max_side in (1600, 1200, 900):
        image.thumbnail((max_side, max_side))
        for quality in (85, 75, 65):
            buffer = io.BytesIO()
            image.save(buffer, 'JPEG', quality=quality, optimize=True)
            if buffer.tell() <= MAX_PHOTO_BYTES:
                return buffer.getvalue()
    return None


def load_service_photos(service_name=None):
    """Photo info (without the image data), newest first."""
    query = SERVICE_PHOTOS.where('Service', '==', service_name) if service_name else SERVICE_PHOTOS
    return newest_first(read_all(query.select(['Service', 'Caption', 'CreatedAt']), 'PhotoID'))


@app.route('/services/<slug>')
def service_page(slug):
    service = SERVICES.get(slug) or abort(404)
    try:
        photos = load_service_photos(service['name'])
    except Exception:
        app.logger.exception('Loading service photos failed.')
        photos = []

    # Fill in the request form for signed-in customers.
    customer = None
    if session.get('role') == 'customer' and session.get('user_id'):
        try:
            document = CUSTOMERS.document(str(session['user_id'])).get()
            customer = document.to_dict() if document.exists else None
        except Exception:
            app.logger.exception('Loading customer for service page failed.')

    return render_template('service.html', slug=slug, service=service, photos=photos, customer=customer)


@app.route('/photos/<photo_id>')
def service_photo(photo_id):
    document = SERVICE_PHOTOS.document(photo_id).get()
    image_data = (document.to_dict() or {}).get('Image') if document.exists else None
    if not image_data:
        abort(404)
    response = Response(bytes(image_data), mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


@app.errorhandler(413)
def upload_too_large(error):
    flash('That photo is too large. Please upload a photo under 20 MB.')
    return to_admin('#work-photos') if session.get('role') == 'admin' else redirect(url_for('home'))


@app.route('/admin/photos/upload', methods=['POST'])
@requires('admin')
def upload_service_photo():
    service_name = request.form.get('Service', '').strip()
    uploaded_file = request.files.get('Photo')

    if service_name not in SERVICE_NAMES:
        flash('Please choose which service the photo is for.')
    elif not uploaded_file or not uploaded_file.filename:
        flash('Please choose a photo to upload.')
    elif (image_data := shrink_photo(uploaded_file)) is None:
        flash('That file could not be used. Please upload a JPG, PNG, or WEBP photo.')
    else:
        try:
            SERVICE_PHOTOS.add({
                'Service': service_name,
                'Caption': request.form.get('Caption', '').strip()[:120],
                'Image': image_data,
                'CreatedAt': firestore.SERVER_TIMESTAMP,
            })
            flash(f'Photo added to {service_name}.')
        except Exception:
            app.logger.exception('Photo upload failed.')
            flash('Unable to upload the photo. Please try again.')
    return to_admin('#work-photos')


@app.route('/admin/photos/<photo_id>/delete', methods=['POST'])
@requires('admin')
def delete_service_photo(photo_id):
    try:
        SERVICE_PHOTOS.document(photo_id).delete()
        flash('Photo deleted.')
    except Exception:
        app.logger.exception('Photo delete failed.')
        flash('Unable to delete the photo. Please try again.')
    return to_admin('#work-photos')


# ==============================
# BUSINESS EXPENSES (admin only)
# ==============================
# Amounts are stored in whole cents so totals always add up exactly.

def load_expenses():
    """Every expense, newest date first."""
    expenses = [expense for expense in read_all(EXPENSES, 'ExpenseID')
                if isinstance(expense.get('AmountCents'), int)]
    for expense in expenses:
        expense['Date'] = str(expense.get('Date', ''))
    return sorted(expenses, key=lambda item: (item['Date'], created_time(item)), reverse=True)


def summarize_expenses(expenses, today=None):
    """Totals for this month, this year, all time, and each month that has expenses."""
    today = today or date.today()
    this_month, this_year = today.strftime('%Y-%m'), today.strftime('%Y')
    summary = {'month': 0, 'year': 0, 'all_time': 0, 'by_month': [],
               'month_label': today.strftime('%B %Y'), 'year_label': this_year}
    by_month = {}

    for expense in expenses:
        cents, month_key = expense['AmountCents'], expense['Date'][:7]
        summary['all_time'] += cents
        summary['year'] += cents if expense['Date'][:4] == this_year else 0
        summary['month'] += cents if month_key == this_month else 0
        if len(month_key) == 7:
            totals = by_month.setdefault(month_key, {'total': 0, 'count': 0})
            totals['total'] += cents
            totals['count'] += 1

    summary['by_month'] = [
        dict(by_month[key], label=datetime.strptime(key, '%Y-%m').strftime('%B %Y'))
        for key in sorted(by_month, reverse=True)
    ]
    return summary


@app.route('/admin/expenses/add', methods=['POST'])
@requires('admin')
def add_expense():
    amount_cents = parse_amount_to_cents(request.form.get('Amount'))
    description = request.form.get('Description', '').strip()[:200]
    try:
        expense_date = datetime.strptime(request.form.get('Date', '').strip(), '%Y-%m-%d').date()
    except ValueError:
        expense_date = None

    problem = first_problem([
        (amount_cents is None, 'Please enter a valid amount, like 45.99.'),
        (not description, 'Please describe what the expense was for.'),
        (expense_date is None, 'Please choose a valid date.'),
        (expense_date is not None and expense_date > date.today(), 'The expense date cannot be in the future.'),
    ])
    if problem:
        flash(problem)
        return to_admin('#expenses')

    try:
        EXPENSES.add({
            'AmountCents': amount_cents,
            'Description': description,
            'Date': expense_date.isoformat(),
            'CreatedAt': firestore.SERVER_TIMESTAMP,
        })
        flash(f'Expense of {format_cents(amount_cents)} added.')
    except Exception:
        app.logger.exception('Adding expense failed.')
        flash('Unable to save the expense. Please try again.')
    return to_admin('#expenses')


@app.route('/admin/expenses/<expense_id>/delete', methods=['POST'])
@requires('admin')
def delete_expense(expense_id):
    try:
        EXPENSES.document(expense_id).delete()
        flash('Expense deleted.')
    except Exception:
        app.logger.exception('Deleting expense failed.')
        flash('Unable to delete the expense. Please try again.')
    return to_admin('#expenses')


# ==============================
# ADMIN: WORK REQUESTS
# ==============================

def admin_status(work_request):
    if is_request_completed(work_request):
        return 'Completed'
    status = work_request.get('Status', 'Pending')
    return 'Awaiting Review' if status == 'Pending' else status


def load_or_log(load, fallback, what):
    """load(), or fallback (logged) if Firestore fails."""
    try:
        return load()
    except Exception:
        app.logger.exception('Loading %s failed.', what)
        return fallback


@app.route('/admin_dashboard')
@requires('admin', 'Please log in with an admin account to view that page.')
def admin_dashboard():
    page = dict(today=date.today().isoformat(), services=SERVICES)
    try:
        requests = read_all(WORK_REQUESTS, 'RequestID')
        for work_request in requests:
            mark_overdue_request_denied(WORK_REQUESTS.document(work_request['RequestID']), work_request)
            work_request['DisplayStatus'] = admin_status(work_request)
        complaints = newest_first(read_all(COMPLAINTS, 'ComplaintID'))
    except Exception:
        app.logger.exception('Firestore admin dashboard query failed.')
        return render_template(
            'admin_dashboard.html', requests=[], complaints=[], photos=[], expenses=[],
            expense_summary=summarize_expenses([]),
            error='Unable to load work requests. Please try again later.', **page), 503

    expenses = load_or_log(load_expenses, None, 'expenses')
    return render_template(
        'admin_dashboard.html',
        requests=newest_first(requests),
        complaints=complaints,
        photos=load_or_log(load_service_photos, [], 'work photos'),
        expenses=expenses or [],
        expense_summary=summarize_expenses(expenses or []),
        expense_error=None if expenses is not None else 'Unable to load expenses right now.',
        **page)


@app.route('/admin/request/<request_id>/update', methods=['POST'])
@requires('admin')
def update_work_request(request_id):
    updated_data = {field: request.form.get(field, '').strip() for field in CUSTOMER_EDITABLE_FIELDS}
    updated_data['State'] = updated_data['State'].upper()

    problem = first_problem([
        (not updated_data['FirstName'] or not updated_data['LastName'],
         'Customer first and last names are required.'),
        (not EMAIL_PATTERN.fullmatch(updated_data['Email']), 'Please enter a valid email address.'),
        (not re.fullmatch(r'[A-Z]{2}', updated_data['State']), 'State must be a two-letter abbreviation.'),
        (not re.fullmatch(r'\d{5}', updated_data['ZipCode']), 'ZIP code must contain exactly 5 digits.'),
        (updated_data['Service'] not in SERVICE_NAMES, 'Please select a valid service.'),
    ])
    if problem:
        flash(problem)
        return to_admin()

    try:
        document = WORK_REQUESTS.document(request_id).get()
        work_request = (document.to_dict() or {}) if document.exists else None
        if work_request is None:
            flash('Work request could not be found.')
        elif work_request.get('Status') == 'Denied' or is_request_completed(work_request):
            flash('Denied or completed work requests can no longer be edited.')
        else:
            WORK_REQUESTS.document(request_id).update(updated_data)
            flash('Work request updated successfully.')
    except Exception:
        app.logger.exception('Work request update failed.')
        flash('Unable to update the work request.')
    return to_admin()


@app.route('/admin/request/<request_id>/status', methods=['POST'])
@requires('admin')
def update_work_request_status(request_id):
    """Accept (with a price) or deny a request, and email the customer when it changes."""
    new_status = request.form.get('status', '')
    if new_status not in ('Accepted', 'Denied'):
        flash('Invalid work request status.')
        return to_admin()

    price_cents = None
    if new_status == 'Accepted':
        price_cents = parse_amount_to_cents(request.form.get('Price'))
        if price_cents is None or price_cents < MIN_ONLINE_PAYMENT_CENTS:
            flash('Enter the price for this job (at least $0.50) before accepting it.')
            return to_admin()

    try:
        request_ref = WORK_REQUESTS.document(request_id)
        document = request_ref.get()
        if not document.exists:
            flash('Work request could not be found.')
            return to_admin()

        work_request = document.to_dict() or {}
        old_status = work_request.get('Status', 'Pending')
        problem = first_problem([
            (is_request_completed(work_request), 'Completed work requests can no longer be changed.'),
            (old_status == 'Denied' and new_status == 'Accepted',
             'Denied work requests cannot be accepted or assigned a price.'),
        ])
        if problem:
            flash(problem)
            return to_admin()
        if mark_overdue_request_denied(request_ref, work_request):
            flash('This request was past its preferred date and has been automatically denied.')
            return to_admin()
        if work_request.get('PaymentStatus') == 'Paid':
            flash('This job has already been paid for, so its status can\'t change here.')
            return to_admin()

        changes = {'Status': new_status}
        if price_cents is not None:
            changes.update(PriceCents=price_cents, PaymentStatus='Unpaid')
            work_request['PriceCents'] = price_cents
        request_ref.update(changes)
        flash(f'Work request successfully marked as {new_status}.')

        if old_status != new_status and not send_request_status_email(work_request, new_status):
            flash('The request status was updated, but the customer notification email could not be sent.')
    except Exception:
        app.logger.exception('Work request status update failed.')
        flash('Unable to update work request status.')
    return to_admin()


@app.route('/admin/request/<request_id>/complete', methods=['POST'])
@requires('admin')
def mark_work_request_completed(request_id):
    try:
        document = WORK_REQUESTS.document(request_id).get()
        if not document.exists:
            flash('Work request could not be found.')
        elif (document.to_dict() or {}).get('Status') != 'Accepted':
            flash('Only accepted work requests can be marked completed.')
        else:
            WORK_REQUESTS.document(request_id).update({'ManuallyCompleted': True})
            flash('Work request marked as completed.')
    except Exception:
        app.logger.exception('Work request completion update failed.')
        flash('Unable to mark the work request as completed.')
    return to_admin()


# ==============================
# CUSTOMER: MY REQUESTS
# ==============================

def load_customer_requests(user_id):
    """The customer's own work requests, newest first, with their display labels."""
    customer_requests = read_all(WORK_REQUESTS.where('CustomerID', '==', str(user_id)), 'RequestID')
    for work_request in customer_requests:
        mark_overdue_request_denied(WORK_REQUESTS.document(work_request['RequestID']), work_request)
        status = work_request['Status'] = work_request.get('Status', 'Pending')
        completed = is_request_completed(work_request)
        work_request['DashboardStatus'] = 'Completed' if completed else status
        work_request['DisplayStatus'] = 'Completed' if completed else CUSTOMER_STATUS_LABELS.get(status, status)

        created_at = work_request.get('CreatedAt')
        if hasattr(created_at, 'strftime'):
            work_request['SubmittedDate'] = created_at.strftime('%b %d, %Y')
            work_request['SubmittedISO'] = created_at.date().isoformat()
        else:
            work_request['SubmittedDate'] = work_request.get('SubmittedDate', 'Not available')
    return newest_first(customer_requests)


def load_customer_complaints(user_id):
    """The customer's complaints, keyed by their work request ID."""
    return {complaint.get('RequestID'): complaint
            for complaint in read_all(COMPLAINTS.where('CustomerID', '==', str(user_id)), 'ComplaintID')}


def validate_customer_request(data, stored):
    """{field: message} for every problem, so each shows next to its field."""
    errors = {}
    for field, label in (('FirstName', 'First name'), ('LastName', 'Last name')):
        if not data[field]:
            errors[field] = f'{label} is required.'
        elif len(data[field]) > 25:
            errors[field] = f'{label} must be 25 characters or fewer.'

    if not EMAIL_PATTERN.fullmatch(data['Email']) or len(data['Email']) > 50:
        errors['Email'] = 'Enter a valid email address of 50 characters or fewer.'
    if data['PhoneNumber'] and len(re.sub(r'\D', '', data['PhoneNumber'])) not in (10, 11):
        errors['PhoneNumber'] = 'Enter a 10 or 11 digit phone number, or leave it blank.'

    for field, label, limit in (('Address', 'Street address', 30), ('City', 'City', 25)):
        if not data[field]:
            errors[field] = f'{label} is required.'
        elif len(data[field]) > limit:
            errors[field] = f'{label} must be {limit} characters or fewer.'

    if not re.fullmatch(r'[A-Z]{2}', data['State']):
        errors['State'] = 'Use the two-letter state abbreviation, like NJ.'
    if not re.fullmatch(r'\d{5}', data['ZipCode']):
        errors['ZipCode'] = 'ZIP code must be exactly 5 digits.'
    if data['Service'] not in SERVICE_NAMES:
        errors['Service'] = 'Choose one of the listed services.'
    if not data['Description']:
        errors['Description'] = 'Tell us a little about the job.'

    preferred = as_date(data['PreferredDate']) if data['PreferredDate'] else None
    if preferred is None:
        errors['PreferredDate'] = 'Choose a preferred date.'
    # A date already on the request may be in the past by now; only a new one must be today or later.
    elif data['PreferredDate'] != stored.get('PreferredDate') and preferred < date.today():
        errors['PreferredDate'] = 'Choose today or a later date.'

    if stored.get('Status') == 'Accepted':
        for field in LOCKED_WHEN_APPROVED:
            if data[field] != stored.get(field, ''):
                errors[field] = 'This job is already approved. Call us to change it.'
    return errors


def render_customer_dashboard(**extra):
    return render_template(
        'customer_dashboard.html',
        services=SERVICE_NAMES,
        today=date.today().isoformat(),
        locked_fields=LOCKED_WHEN_APPROVED,
        online_payments=online_payments_ready(),
        **extra)


@app.route('/my-requests')
@requires('customer', 'Please log in to view your work requests.')
def customer_dashboard():
    user_id = session['user_id']
    try:
        customer_requests = load_customer_requests(user_id)
        customer_complaints = load_customer_complaints(user_id)
    except Exception:
        app.logger.exception('Loading customer work requests failed.')
        return render_customer_dashboard(
            requests=[], complaints={},
            error='Unable to load your work requests. Please try again later.'), 503

    return render_customer_dashboard(
        requests=customer_requests,
        complaints=customer_complaints,
        selected_id=request.args.get('selected', ''))


@app.route('/my-requests/<request_id>/update', methods=['POST'])
@requires('customer', 'Please log in to update your work request.')
def update_customer_work_request(request_id):
    user_id = session['user_id']
    updated_data = {field: request.form.get(field, '').strip() for field in CUSTOMER_EDITABLE_FIELDS}
    updated_data['Email'] = updated_data['Email'].lower()
    updated_data['State'] = updated_data['State'].upper()

    try:
        request_ref, work_request = own_request(request_id, user_id)
        if work_request is None:
            flash('That work request could not be found.')
            return to_requests()

        work_request['Status'] = work_request.get('Status', 'Pending')
        if work_request['Status'] not in ('Pending', 'Accepted'):
            flash('This request can no longer be changed.')
            return to_requests(request_id)

        errors = validate_customer_request(updated_data, work_request)
        if errors:
            # Show the form again with what they typed and each error by its field.
            return render_customer_dashboard(
                requests=load_customer_requests(user_id),
                complaints=load_customer_complaints(user_id),
                selected_id=request_id,
                edit_request_id=request_id,
                edit_values=updated_data,
                edit_errors=errors), 400

        request_ref.update(updated_data)
        flash('Your request has been updated.', 'success')
    except Exception:
        app.logger.exception('Customer work request update failed.')
        flash('Unable to update your work request. Please try again.')
    return to_requests(request_id)


@app.route('/my-requests/<request_id>/withdraw', methods=['POST'])
@requires('customer', 'Please log in to manage your work requests.')
def withdraw_customer_work_request(request_id):
    try:
        request_ref, work_request = own_request(request_id, session['user_id'])
        if work_request is None:
            flash('That work request could not be found.')
            return to_requests()
        # Once we've approved or denied a job, it stays on record.
        if work_request.get('Status', 'Pending') != 'Pending':
            flash('Only requests we haven\'t reviewed yet can be withdrawn. Call us about this one.')
            return to_requests(request_id)
        request_ref.delete()
        flash('Request withdrawn.', 'success')
    except Exception:
        app.logger.exception('Customer work request withdraw failed.')
        flash('Unable to withdraw your request. Please try again.')
        return to_requests(request_id)
    return to_requests()


@app.route('/my-requests/<request_id>/complaint', methods=['POST'])
@requires('customer', 'Please log in to submit a complaint.')
def submit_job_complaint(request_id):
    user_id = session['user_id']
    description = request.form.get('Complaint', '').strip()
    if not 10 <= len(description) <= 2000:
        flash('Please describe the issue in 10 to 2,000 characters.')
        return to_requests(request_id)

    try:
        _, work_request = own_request(request_id, user_id)
        if work_request is None:
            flash('That completed job could not be found.')
            return to_requests()
        if not is_request_completed(work_request):
            flash('You can submit a complaint after the job is completed.')
            return to_requests(request_id)

        complaint = {
            'RequestID': request_id,
            'CustomerID': str(user_id),
            'CustomerName': f"{work_request.get('FirstName', '')} {work_request.get('LastName', '')}".strip(),
            'CustomerEmail': work_request.get('Email', ''),
            'CustomerPhone': work_request.get('PhoneNumber', ''),
            'Service': work_request.get('Service', ''),
            'Address': ', '.join(filter(None, (work_request.get(field, '')
                                               for field in ('Address', 'City', 'State', 'ZipCode')))),
            'Description': description,
            'Status': 'Open',
            'CreatedAt': firestore.SERVER_TIMESTAMP,
        }
        # One complaint per job: the document ID is the request ID.
        COMPLAINTS.document(request_id).create(complaint)
    except AlreadyExists:
        flash('A complaint has already been submitted for this job.')
        return to_requests(request_id)
    except Exception:
        app.logger.exception('Customer job complaint submission failed.')
        flash('Unable to submit your complaint. Please try again.')
        return to_requests(request_id)

    flash('Your complaint has been submitted.', 'success')
    if not send_new_complaint_email(complaint):
        flash('Your complaint was saved, but the admin notification email could not be sent.')
    return to_requests(request_id)


# ==============================
# PAYMENTS
# ==============================
# When the admin approves a job they set its price (PriceCents). The customer
# then pays online through Stripe Checkout, or chooses to pay in person and the
# admin marks it paid. Card details only ever go to Stripe, never this server,
# and the amount always comes from Firestore, never from the browser.
#
# Fields on a WorkRequest:
#   PriceCents       what the job costs, in cents
#   PaymentMethod    '' | 'Online' | 'In person'
#   PaymentStatus    'Unpaid' | 'Paid'
#   AmountPaidCents, PaidAt, StripeSessionID, StripePaymentIntent

STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY', '').strip()
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET', '').strip()
stripe.api_key = STRIPE_SECRET_KEY or None
MIN_ONLINE_PAYMENT_CENTS = 50  # Stripe's smallest USD charge


def online_payments_ready():
    # Ignore an empty key or the placeholder from .env.example.
    return STRIPE_SECRET_KEY.startswith(('sk_', 'rk_')) and '...' not in STRIPE_SECRET_KEY


def payment_problem(work_request):
    """Why this request can't be paid right now, or None if it can."""
    return first_problem([
        (work_request.get('Status') != 'Accepted', 'You can pay once we\'ve approved the job.'),
        (work_request.get('PaymentStatus') == 'Paid', 'This job is already paid for. Thank you!'),
        (not isinstance(work_request.get('PriceCents'), int),
         'We haven\'t set a price for this job yet. Call us and we\'ll sort it out.'),
    ])


def mark_request_paid(request_id, checkout_session):
    """Record a finished Stripe Checkout payment. Safe to call more than once."""
    if checkout_session.get('payment_status') != 'paid':
        return False
    if (checkout_session.get('metadata') or {}).get('request_id') != request_id:
        return False

    request_ref = WORK_REQUESTS.document(request_id)
    document = request_ref.get()
    if not document.exists:
        return False
    if (document.to_dict() or {}).get('PaymentStatus') != 'Paid':
        request_ref.update({
            'PaymentStatus': 'Paid',
            'PaymentMethod': 'Online',
            'AmountPaidCents': checkout_session.get('amount_total'),
            'PaidAt': datetime.now(timezone.utc),
            'StripeSessionID': checkout_session.get('id'),
            'StripePaymentIntent': checkout_session.get('payment_intent') or '',
        })
    return True


@app.route('/my-requests/<request_id>/pay', methods=['POST'])
@requires('customer', 'Please log in to pay for your job.')
def pay_online(request_id):
    user_id = session['user_id']
    try:
        request_ref, work_request = own_request(request_id, user_id)
    except Exception:
        app.logger.exception('Loading work request for payment failed.')
        flash('We couldn\'t start your payment. Please try again.')
        return to_requests(request_id)

    if work_request is None:
        flash('That work request could not be found.')
        return to_requests()
    problem = payment_problem(work_request) or (
        None if online_payments_ready()
        else 'Online payment isn\'t set up yet. You can pay in person, or call us.')
    if problem:
        flash(problem)
        return to_requests(request_id)

    return_url = url_for('payment_complete', request_id=request_id, _external=True)
    try:
        checkout = stripe.checkout.Session.create(
            mode='payment',
            line_items=[{
                'quantity': 1,
                'price_data': {
                    'currency': 'usd',
                    'unit_amount': work_request['PriceCents'],
                    'product_data': {
                        'name': f"{work_request.get('Service', 'Work request')} - Universal Power Washing",
                        'description': work_request.get('Address') or None,
                    },
                },
            }],
            customer_email=work_request.get('Email') or None,
            client_reference_id=request_id,
            metadata={'request_id': request_id, 'customer_id': str(user_id)},
            payment_intent_data={'metadata': {'request_id': request_id}},
            # Stripe fills in {CHECKOUT_SESSION_ID}; it must not be URL-encoded.
            success_url=return_url + '?session_id={CHECKOUT_SESSION_ID}',
            cancel_url=url_for('customer_dashboard', selected=request_id, _external=True),
        )
        request_ref.update({'StripeSessionID': checkout.id, 'PaymentMethod': 'Online'})
    except Exception:
        app.logger.exception('Creating Stripe Checkout session failed.')
        flash('We couldn\'t start your payment. Please try again, or pay in person.')
        return to_requests(request_id)

    return redirect(checkout.url, code=303)


@app.route('/my-requests/<request_id>/payment-complete')
@requires('customer', 'Please log in to see your payment.')
def payment_complete(request_id):
    """Where Stripe sends the customer back after paying."""
    try:
        _, work_request = own_request(request_id, session['user_id'])
        if work_request is None:
            flash('That work request could not be found.')
            return to_requests()
        if work_request.get('PaymentStatus') == 'Paid' or mark_request_paid(
                request_id, stripe.checkout.Session.retrieve(request.args.get('session_id', '')).to_dict()):
            flash('Payment received. Thank you!', 'success')
        else:
            flash('Your payment hasn\'t gone through yet. If you were charged, it will show here shortly.')
    except Exception:
        app.logger.exception('Checking Stripe payment failed.')
        flash('We couldn\'t confirm your payment yet. If you were charged, it will show here shortly.')
    return to_requests(request_id)


@app.route('/stripe/webhook', methods=['POST'])
def stripe_webhook():
    """Stripe tells us about finished payments here, even if the customer closed the tab."""
    if not STRIPE_WEBHOOK_SECRET:
        abort(404)

    payload = request.get_data()
    try:
        stripe.Webhook.construct_event(payload, request.headers.get('Stripe-Signature', ''), STRIPE_WEBHOOK_SECRET)
    except Exception:
        app.logger.warning('Rejected a Stripe webhook with a bad signature.')
        return 'Bad signature', 400

    event = json.loads(payload)
    if event.get('type') in ('checkout.session.completed', 'checkout.session.async_payment_succeeded'):
        checkout = (event.get('data') or {}).get('object') or {}
        request_id = (checkout.get('metadata') or {}).get('request_id')
        if request_id:
            try:
                mark_request_paid(request_id, checkout)
            except Exception:
                app.logger.exception('Recording Stripe payment failed.')
                return 'Try again', 500
    return '', 200


@app.route('/my-requests/<request_id>/pay-in-person', methods=['POST'])
@requires('customer', 'Please log in to manage your work requests.')
def choose_pay_in_person(request_id):
    try:
        request_ref, work_request = own_request(request_id, session['user_id'])
        if work_request is None:
            flash('That work request could not be found.')
            return to_requests()
        problem = payment_problem(work_request)
        if problem:
            flash(problem)
        else:
            request_ref.update({'PaymentMethod': 'In person'})
            flash('Got it. You\'ll pay when we do the job.', 'success')
    except Exception:
        app.logger.exception('Choosing in-person payment failed.')
        flash('Unable to save your choice. Please try again.')
    return to_requests(request_id)


@app.route('/admin/request/<request_id>/price', methods=['POST'])
@requires('admin')
def update_request_price(request_id):
    price_cents = parse_amount_to_cents(request.form.get('Price'))
    if price_cents is None or price_cents < MIN_ONLINE_PAYMENT_CENTS:
        flash('Enter a price of at least $0.50.')
        return to_admin()
    try:
        document = WORK_REQUESTS.document(request_id).get()
        if not document.exists:
            flash('Work request could not be found.')
        elif (document.to_dict() or {}).get('PaymentStatus') == 'Paid':
            flash('This job is already paid for, so its price can\'t change.')
        else:
            WORK_REQUESTS.document(request_id).update({'PriceCents': price_cents})
            flash(f'Price updated to {format_cents(price_cents)}.')
    except Exception:
        app.logger.exception('Updating job price failed.')
        flash('Unable to update the price.')
    return to_admin()


@app.route('/admin/request/<request_id>/mark-paid', methods=['POST'])
@requires('admin')
def mark_paid_in_person(request_id):
    try:
        document = WORK_REQUESTS.document(request_id).get()
        work_request = (document.to_dict() or {}) if document.exists else None
        if work_request is None:
            flash('Work request could not be found.')
        elif work_request.get('Status') != 'Accepted' or not isinstance(work_request.get('PriceCents'), int):
            flash('Only approved jobs with a price can be marked paid.')
        elif work_request.get('PaymentStatus') == 'Paid':
            flash('This job is already marked paid.')
        else:
            WORK_REQUESTS.document(request_id).update({
                'PaymentStatus': 'Paid',
                'PaymentMethod': 'In person',
                'AmountPaidCents': work_request['PriceCents'],
                'PaidAt': datetime.now(timezone.utc),
            })
            flash(f'Marked {format_cents(work_request["PriceCents"])} as paid in person.')
    except Exception:
        app.logger.exception('Marking job paid failed.')
        flash('Unable to mark this job paid.')
    return to_admin()


# ==============================
# CUSTOMER: NEW REQUEST AND PROFILE
# ==============================

@app.route('/request_work', methods=['GET', 'POST'])
@requires('customer', 'Please log in to request work.')
def request_work():
    customer = signed_in_customer()
    if customer is None:
        return redirect(url_for('login'))

    if request.method == 'POST':
        form = {field: request.form.get(field, '').strip() for field in CUSTOMER_EDITABLE_FIELDS}
        form['State'] = form['State'].upper()
        form['Email'] = form['Email'].lower()

        problem = first_problem([
            (form['Service'] not in SERVICE_NAMES, 'Please select a valid service.'),
            (not form['PreferredDate'] or not form['Description'],
             'Please enter a preferred date and job description.'),
            (not all(form[field] for field in ('Address', 'City', 'State', 'ZipCode')),
             'Please complete the property address.'),
            (not re.fullmatch(r'[A-Z]{2}', form['State']), 'Please enter a valid two-letter state abbreviation.'),
            (not re.fullmatch(r'\d{5}', form['ZipCode']), 'Please enter a valid 5-digit ZIP code.'),
            (not form['FirstName'] or not form['LastName'] or not form['Email'],
             'Please complete your contact information.'),
        ])
        if problem:
            flash(problem)
        else:
            # The address and contact details belong to this request only;
            # they do not change the customer's profile.
            work_request_data = dict(form, CustomerID=customer['CustomerID'], Status='Pending',
                                     CreatedAt=firestore.SERVER_TIMESTAMP)
            try:
                _, new_request = WORK_REQUESTS.add(work_request_data)
                flash("Request sent. We'll review it and get back to you with a quote.", 'success')
                if not send_new_request_email(work_request_data):
                    flash('Your request was saved, but the admin notification email could not be sent.')
                # Land on the new request so the customer sees it waiting for review.
                return to_requests(new_request.id)
            except Exception:
                app.logger.exception('Work request submission failed.')
                flash('Unable to submit your request. Please try again.')

    return render_template('request_work.html', customer=customer, services=SERVICE_NAMES)


@app.route('/profile')
@requires('customer', 'Please log in to view your profile.')
def profile():
    customer = signed_in_customer()
    if customer is None:
        return redirect(url_for('login'))
    return render_template('profile.html', customer=customer)


@app.route('/update_profile', methods=['POST'])
@requires('customer', 'Please log in to update your profile.')
def update_profile():
    form = {field: request.form.get(field, '').strip()
            for field in ('FirstName', 'LastName', 'Email', 'PhoneNumber', 'Address', 'City', 'State', 'ZipCode')}
    form['Email'] = form['Email'].lower()
    form['State'] = form['State'].upper()
    phone_digits = re.sub(r'\D', '', form['PhoneNumber'])

    problem = first_problem([
        (not form['FirstName'] or not form['LastName'] or not form['Email'],
         'First name, last name, and email are required.'),
        (len(form['FirstName']) > 25 or len(form['LastName']) > 25,
         'First and last names must be 25 characters or fewer.'),
        (len(form['Email']) > 50 or not EMAIL_PATTERN.fullmatch(form['Email']), 'Please enter a valid email address.'),
        (len(form['Address']) > 30 or len(form['City']) > 25, 'Address or city exceeds the allowed length.'),
        (form['State'] and not re.fullmatch(r'[A-Z]{2}', form['State']), 'State must be a two-letter abbreviation.'),
        (form['PhoneNumber'] and not re.fullmatch(r'\d{10,11}', phone_digits),
         'Please enter a valid 10 or 11 digit phone number.'),
        (form['ZipCode'] and not re.fullmatch(r'\d{5}', form['ZipCode']), 'ZIP code must contain exactly 5 digits.'),
    ])
    if problem:
        flash(problem)
        return redirect(url_for('profile'))

    user_id = str(session['user_id'])
    try:
        if signed_in_customer() is None:
            return redirect(url_for('login'))
        # The email must not belong to another account.
        if any(other.id != user_id for other in CUSTOMERS.where('Email', '==', form['Email']).limit(2).stream()):
            flash('That email address is already in use.')
            return redirect(url_for('profile'))

        form['PhoneNumber'] = phone_digits
        CUSTOMERS.document(user_id).update(
            {field: value or None for field, value in form.items()})
        session.update(first_name=form['FirstName'], last_name=form['LastName'])
        flash('Your profile has been updated successfully.')
    except Exception:
        app.logger.exception('Firestore profile update failed.')
        flash('Unable to update your profile. Please try again.')
    return redirect(url_for('profile'))


@app.route('/change_password', methods=['POST'])
@requires('customer', 'Please log in to change your password.')
def change_password():
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')

    problem = first_problem([
        (not current_password or not new_password or not request.form.get('confirm_password'),
         'Please complete all password fields.'),
        (len(new_password) < 8, 'Your new password must be at least 8 characters long.'),
        (new_password != request.form.get('confirm_password', ''), 'The new passwords do not match.'),
    ])
    if problem:
        flash(problem)
        return redirect(url_for('profile'))

    try:
        customer = signed_in_customer()
        if customer is None:
            return redirect(url_for('login'))
        stored_password = customer.get('Password', '')
        if not isinstance(stored_password, str) or not check_password_hash(stored_password, current_password):
            flash('Your current password is incorrect.')
        else:
            CUSTOMERS.document(customer['CustomerID']).update({'Password': generate_password_hash(new_password)})
            flash('Your password has been changed successfully.')
    except Exception:
        app.logger.exception('Firestore password update failed.')
        flash('Unable to change your password. Please try again.')
    return redirect(url_for('profile'))


if __name__ == '__main__':
    # Port 5000 is taken by macOS AirPlay Receiver, which answers localhost:5000 with a blank page.
    app.run(debug=True, port=int(os.environ.get('PORT', 5001)))
