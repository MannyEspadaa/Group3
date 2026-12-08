import io
import json
import os
import re
import hashlib
import hmac
import secrets
import uuid
from datetime import date, datetime, timezone
from werkzeug.utils import secure_filename
from firebase_admin import firestore
from PIL import Image, ImageOps

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, jsonify, flash, abort, Response
)

from werkzeug.security import generate_password_hash, check_password_hash
from google.api_core.exceptions import AlreadyExists, GoogleAPICallError
from firebase_config import db

from dotenv import load_dotenv
load_dotenv()

import stripe

from email_notifications import (
    send_new_request_email,
    send_request_status_email,
    send_new_complaint_email,
    send_payment_receipt_email
)

app = Flask(__name__)

app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)

EMAIL_PATTERN = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

# Firestore collection
CUSTOMERS = db.collection("Customer")


# Find a customer using their email address
def find_customer_by_email(email):

    customers = CUSTOMERS.where(
        "Email", "==", email
    ).limit(1).stream()

    for document in customers:
        customer = document.to_dict()
        customer["CustomerID"] = document.id
        return customer

    return None


def firebase_admin_authenticated(email, password):
    try:
        admin_documents = db.collection('Admin').where(
            'Email', '==', email
        ).limit(1).stream()
        for document in admin_documents:
            admin = document.to_dict() or {}
            stored_password = admin.get('Password', '')
            if not isinstance(stored_password, str):
                return False
            if stored_password.startswith(('scrypt:', 'pbkdf2:')):
                return check_password_hash(stored_password, password)
            return bool(stored_password) and hmac.compare_digest(
                stored_password.encode('utf-8'), password.encode('utf-8')
            )
        return False
    except GoogleAPICallError as error:
        raise RuntimeError('Unable to check Firestore admin credentials.') from error


# HOME PAGE
@app.route('/')
def home():
    return render_template('home.html')

# ==============================
# SERVICE PAGES AND WORK PHOTOS
# ==============================

# Photos are stored in Firestore, so they must fit in one document (1 MB max).
SERVICE_PHOTOS = db.collection('ServicePhotos')
MAX_PHOTO_BYTES = 900 * 1024
MAX_COMPLAINT_PHOTOS = 3
MAX_COMPLAINT_PHOTO_BYTES = 250 * 1024
ALLOWED_PHOTO_FORMATS = {'JPEG', 'PNG', 'WEBP'}

# Reject uploads bigger than 20 MB before they are processed.
app.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024


@app.errorhandler(413)
def upload_too_large(error):
    flash('That photo is too large. Please upload a photo under 20 MB.')
    if session.get('role') == 'admin':
        return redirect(url_for('admin_dashboard') + '#work-photos')
    if request.endpoint in ('submit_job_complaint', 'update_job_complaint'):
        return redirect(url_for(
            'customer_dashboard',
            selected=(request.view_args or {}).get('request_id', '')
        ))
    return redirect(url_for('home'))

# One entry per service page. The key is the page address: /services/<key>
SERVICES = {
    'powerwashing': {
        'name': 'Powerwashing',
        'icon': 'spray',
        'tagline': 'Clean surfaces, inside and out.',
        'tags': 'Residential · Commercial',
        'description': 'Driveways, siding, decks, patios, and more. '
                       'We blast away dirt, mold, and grime so your '
                       'property looks like new.',
    },
    'yard-clean-up': {
        'name': 'Yard Clean Up',
        'icon': 'leaf',
        'tagline': 'Yard cleanup and maintenance made easy.',
        'tags': 'Hedge Trimming · Garden Cleanups · Gutter Cleaning',
        'description': 'From overgrown hedges to leaf-filled gutters, '
                       'we get your yard back in shape.',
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
        'description': 'Fresh paint, clean carpets, and the small fixes '
                       'that make a home feel cared for.',
    },
}


def shrink_photo(uploaded_file, max_bytes=MAX_PHOTO_BYTES):
    """Resize an uploaded photo to a web-friendly JPEG that fits in Firestore.

    Returns the JPEG bytes, or None if the file is not a supported image.
    """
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
            if buffer.tell() <= max_bytes:
                return buffer.getvalue()

    return None


def load_service_photos(service_name=None):
    """Return photo info (without the image data), newest first."""
    query = SERVICE_PHOTOS
    if service_name:
        query = query.where('Service', '==', service_name)

    photos = []
    for document in query.select(['Service', 'Caption', 'CreatedAt']).stream():
        photo = document.to_dict() or {}
        photo['PhotoID'] = document.id
        photos.append(photo)

    photos.sort(
        key=lambda item: (
            item['CreatedAt'].timestamp()
            if hasattr(item.get('CreatedAt'), 'timestamp')
            else 0
        ),
        reverse=True
    )
    return photos


# SERVICE PAGE (photos of past work + request form)
@app.route('/services/<slug>')
def service_page(slug):
    service = SERVICES.get(slug)
    if not service:
        abort(404)

    try:
        photos = load_service_photos(service['name'])
    except Exception:
        app.logger.exception('Loading service photos failed.')
        photos = []

    # Pre-fill the request form for logged-in customers.
    customer = None
    user_id = session.get('user_id')
    if user_id and session.get('role') == 'customer':
        try:
            customer_document = CUSTOMERS.document(str(user_id)).get()
            if customer_document.exists:
                customer = customer_document.to_dict()
        except Exception:
            app.logger.exception('Loading customer for service page failed.')

    return render_template(
        'service.html',
        slug=slug,
        service=service,
        photos=photos,
        customer=customer
    )


# SHOW ONE PHOTO
@app.route('/photos/<photo_id>')
def service_photo(photo_id):
    document = SERVICE_PHOTOS.document(photo_id).get()
    if not document.exists:
        abort(404)

    image_data = (document.to_dict() or {}).get('Image')
    if not image_data:
        abort(404)

    response = Response(bytes(image_data), mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


# ADMIN: UPLOAD A PHOTO
@app.route('/admin/photos/upload', methods=['POST'])
def upload_service_photo():
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    service_name = request.form.get('Service', '').strip()
    caption = request.form.get('Caption', '').strip()[:120]
    uploaded_file = request.files.get('Photo')

    valid_names = [service['name'] for service in SERVICES.values()]
    if service_name not in valid_names:
        flash('Please choose which service the photo is for.')
        return redirect(url_for('admin_dashboard') + '#work-photos')

    if not uploaded_file or not uploaded_file.filename:
        flash('Please choose a photo to upload.')
        return redirect(url_for('admin_dashboard') + '#work-photos')

    image_data = shrink_photo(uploaded_file)
    if image_data is None:
        flash('That file could not be used. Please upload a JPG, PNG, or WEBP photo.')
        return redirect(url_for('admin_dashboard') + '#work-photos')

    try:
        SERVICE_PHOTOS.add({
            'Service': service_name,
            'Caption': caption,
            'Image': image_data,
            'CreatedAt': firestore.SERVER_TIMESTAMP
        })
        flash(f'Photo added to {service_name}.')
    except Exception:
        app.logger.exception('Photo upload failed.')
        flash('Unable to upload the photo. Please try again.')

    return redirect(url_for('admin_dashboard') + '#work-photos')


# ADMIN: DELETE A PHOTO
@app.route('/admin/photos/<photo_id>/delete', methods=['POST'])
def delete_service_photo(photo_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    try:
        SERVICE_PHOTOS.document(photo_id).delete()
        flash('Photo deleted.')
    except Exception:
        app.logger.exception('Photo delete failed.')
        flash('Unable to delete the photo. Please try again.')

    return redirect(url_for('admin_dashboard') + '#work-photos')


# ==============================
# BUSINESS EXPENSES (admin only)
# ==============================

# Amounts are stored in whole cents so totals always add up exactly.
EXPENSES = db.collection('Expenses')
MAX_EXPENSE_CENTS = 100_000_000  # $1,000,000 per entry
EXPENSE_AMOUNT_PATTERN = re.compile(r'^\d+(\.\d{1,2})?$')


def parse_amount_to_cents(text):
    """Turn '1,234.5' or '$12' into cents. Returns None if it is not a valid amount."""
    cleaned = (text or '').strip().replace('$', '').replace(',', '')
    if not EXPENSE_AMOUNT_PATTERN.match(cleaned):
        return None
    dollars, _, cents = cleaned.partition('.')
    total = int(dollars) * 100 + int((cents + '00')[:2])
    if total <= 0 or total > MAX_EXPENSE_CENTS:
        return None
    return total


def format_cents(cents):
    return '${:,.2f}'.format((cents or 0) / 100)


app.jinja_env.filters['money'] = format_cents


def friendly_date(value):
    """'2026-12-12' -> 'Sat, Dec 12' (adds the year when it isn't this year)."""
    if isinstance(value, datetime):
        value = value.date()
    try:
        day = date.fromisoformat(str(value))
    except ValueError:
        return value or ''
    label = day.strftime('%a, %b ') + str(day.day)
    if day.year != date.today().year:
        label += f', {day.year}'
    return label


app.jinja_env.filters['friendly_date'] = friendly_date

# The business's phone numbers, as printed on its logo.
app.jinja_env.globals['BUSINESS_PHONES'] = ('732-267-8812', '732-615-8559')


def load_expenses():
    """Return every expense, newest date first."""
    expenses = []
    for document in EXPENSES.stream():
        expense = document.to_dict() or {}
        expense['ExpenseID'] = document.id
        if not isinstance(expense.get('AmountCents'), int):
            continue
        expense['Date'] = str(expense.get('Date', ''))
        expenses.append(expense)

    expenses.sort(
        key=lambda item: (
            item['Date'],
            item['CreatedAt'].timestamp()
            if hasattr(item.get('CreatedAt'), 'timestamp') else 0
        ),
        reverse=True
    )
    return expenses


def summarize_expenses(expenses, today=None):
    """Totals for this month, this year, all time, and each month that has expenses."""
    today = today or date.today()
    this_month = today.strftime('%Y-%m')
    this_year = today.strftime('%Y')

    summary = {'month': 0, 'year': 0, 'all_time': 0, 'by_month': []}
    by_month = {}

    for expense in expenses:
        cents = expense['AmountCents']
        month_key = expense['Date'][:7]
        summary['all_time'] += cents
        if expense['Date'][:4] == this_year:
            summary['year'] += cents
        if month_key == this_month:
            summary['month'] += cents
        if len(month_key) == 7:
            totals = by_month.setdefault(month_key, {'total': 0, 'count': 0})
            totals['total'] += cents
            totals['count'] += 1

    for month_key in sorted(by_month, reverse=True):
        summary['by_month'].append({
            'label': datetime.strptime(month_key, '%Y-%m').strftime('%B %Y'),
            'total': by_month[month_key]['total'],
            'count': by_month[month_key]['count'],
        })

    summary['month_label'] = today.strftime('%B %Y')
    summary['year_label'] = this_year
    return summary


def load_completed_paid_requests():
    """Return jobs explicitly marked complete and confirmed as paid."""
    revenue_requests = []
    for document in db.collection('WorkRequests').stream():
        work_request = document.to_dict() or {}
        if (work_request.get('PaymentStatus') != 'Paid'
                or not work_request.get('ManuallyCompleted')):
            continue

        amount_cents = work_request.get('AmountPaidCents')
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            continue

        paid_at = work_request.get('PaidAt') or work_request.get('CompletedAt')
        if isinstance(paid_at, datetime):
            paid_date = paid_at.date().isoformat()
        elif isinstance(paid_at, date):
            paid_date = paid_at.isoformat()
        else:
            # Do not guess a revenue date when the payment timestamp is missing.
            paid_date = ''

        work_request['RequestID'] = document.id
        work_request['RevenueDate'] = paid_date
        work_request['RevenueDateLabel'] = (
            friendly_date(paid_date) if paid_date else 'Date unavailable'
        )
        work_request['RevenueAmountCents'] = amount_cents
        revenue_requests.append(work_request)

    revenue_requests.sort(key=lambda item: item.get('RevenueDate', ''), reverse=True)
    return revenue_requests


def summarize_revenue(revenue_requests, today=None):
    """Summarize collected revenue from completed and paid work requests."""
    today = today or date.today()
    this_month = today.strftime('%Y-%m')
    this_year = today.strftime('%Y')
    summary = {'month': 0, 'year': 0, 'all_time': 0, 'by_month': []}
    by_month = {}

    for work_request in revenue_requests:
        paid_date = work_request.get('RevenueDate', '')
        if len(paid_date) < 7:
            continue
        cents = work_request['RevenueAmountCents']
        month_key = paid_date[:7]
        summary['all_time'] += cents
        if paid_date[:4] == this_year:
            summary['year'] += cents
        if month_key == this_month:
            summary['month'] += cents
        totals = by_month.setdefault(month_key, {'total': 0, 'count': 0})
        totals['total'] += cents
        totals['count'] += 1

    for month_key in sorted(by_month, reverse=True):
        summary['by_month'].append({
            'label': datetime.strptime(month_key, '%Y-%m').strftime('%B %Y'),
            'total': by_month[month_key]['total'],
            'count': by_month[month_key]['count'],
        })

    summary['month_label'] = today.strftime('%B %Y')
    summary['year_label'] = this_year
    return summary


# ADMIN: ADD AN EXPENSE
@app.route('/admin/expenses/add', methods=['POST'])
def add_expense():
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    back = url_for('admin_dashboard') + '#expenses'
    amount_cents = parse_amount_to_cents(request.form.get('Amount'))
    description = request.form.get('Description', '').strip()[:200]
    expense_date = request.form.get('Date', '').strip()

    if amount_cents is None:
        flash('Please enter a valid amount, like 45.99.')
        return redirect(back)

    if not description:
        flash('Please describe what the expense was for.')
        return redirect(back)

    try:
        parsed_date = datetime.strptime(expense_date, '%Y-%m-%d').date()
    except ValueError:
        flash('Please choose a valid date.')
        return redirect(back)

    if parsed_date > date.today():
        flash('The expense date cannot be in the future.')
        return redirect(back)

    try:
        EXPENSES.add({
            'AmountCents': amount_cents,
            'Description': description,
            'Date': parsed_date.isoformat(),
            'CreatedAt': firestore.SERVER_TIMESTAMP,
        })
        flash(f'Expense of {format_cents(amount_cents)} added.')
    except Exception:
        app.logger.exception('Adding expense failed.')
        flash('Unable to save the expense. Please try again.')

    return redirect(back)


# ADMIN: DELETE AN EXPENSE
@app.route('/admin/expenses/<expense_id>/delete', methods=['POST'])
def delete_expense(expense_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    try:
        EXPENSES.document(expense_id).delete()
        flash('Expense deleted.')
    except Exception:
        app.logger.exception('Deleting expense failed.')
        flash('Unable to delete the expense. Please try again.')

    return redirect(url_for('admin_dashboard') + '#expenses')


# LOGIN
@app.route('/login', methods=['GET', 'POST'])
def login():

    if request.method == 'POST':

        session.clear()
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''

        firebase_admin_unavailable = False
        try:
            is_admin = firebase_admin_authenticated(email, password)
        except RuntimeError:
            app.logger.exception("Firebase admin login failed.")
            firebase_admin_unavailable = True
        else:
            if is_admin:
                session.clear()
                session['role'] = 'admin'
                session['first_name'] = 'Admin'
                return redirect(url_for('admin_dashboard'))

        # Find customer in Firestore
        customer = find_customer_by_email(email)

        # Check if customer exists and password matches
        if customer and check_password_hash(
            customer.get('Password', ''),
            password
        ):

            # Save customer information in session
            session.clear()
            session['user_id'] = customer['CustomerID']
            session['role'] = 'customer'
            session['first_name'] = customer['FirstName']
            session['last_name'] = customer['LastName']

            return redirect(url_for('customer_dashboard'))

        if firebase_admin_unavailable:
            flash('Admin sign-in is temporarily unavailable.')
            return render_template('login.html'), 503

        flash('Incorrect email or password.')

    return render_template('login.html')

# REGISTER
@app.route('/register', methods=['GET', 'POST'])
def register():

    if request.method == 'POST':

        first_name = (request.form.get('first') or '').strip()
        last_name = (request.form.get('last') or '').strip()
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        # VALIDATION

        if not first_name or not last_name:
            return render_template(
                'register.html',
                error='First and last name are required.'
            )

        if len(first_name) > 25 or len(last_name) > 25:
            return render_template(
                'register.html',
                error='Names must be 25 characters or fewer.'
            )

        if not EMAIL_PATTERN.fullmatch(email):
            return render_template(
                'register.html',
                error='Please enter a valid email address.'
            )

        if len(email) > 50:
            return render_template(
                'register.html',
                error='Email must be 50 characters or fewer.'
            )

        if len(password) < 12:
            return render_template(
                'register.html',
                error='Password must be at least 12 characters long.'
            )

        if len(password) > 128:
            return render_template(
                'register.html',
                error='Password must be 128 characters or fewer.'
            )

        if password != confirm_password:
            return render_template(
                'register.html',
                error='Passwords do not match.'
            )

        # Create a consistent document ID from the email.
        # This helps prevent duplicate registrations.

        customer_id = hashlib.sha256(
            email.encode('utf-8')
        ).hexdigest()

        customer_ref = CUSTOMERS.document(customer_id)

        # CUSTOMER DATA

        customer_data = {
            'CustomerID': customer_id,
            'FirstName': first_name,
            'LastName': last_name,
            'Email': email,
            'Password': generate_password_hash(password),
            'PhoneNumber': None,
            'Address': None,
            'City': None,
            'State': None,
            'ZipCode': None
        }

        try:

            # Create fails if the document ID already exists.
            customer_ref.create(customer_data)

        except AlreadyExists:

            return render_template(
                'register.html',
                error='An account with that email already exists.'
            )

        except Exception:

            app.logger.exception("Firestore registration failed.")

            return render_template(
                'register.html',
                error='Registration is temporarily unavailable. Please try again.'
            ), 503

        # SAVE SESSION

        session.clear()
        session['user_id'] = customer_id
        session['role'] = 'customer'
        session['first_name'] = first_name
        session['last_name'] = last_name

        return redirect(url_for('customer_dashboard'))

    return render_template('register.html')

# ADMIN DASHBOARD
@app.route('/admin_dashboard', methods=['GET', 'POST'])
def admin_dashboard():
    if session.get('role') != 'admin':
        flash('Please log in with an admin account to view that page.')
        return redirect(url_for('login'))

    try:
        work_requests = db.collection('WorkRequests').stream()

        requests = []

        for document in work_requests:
            work_request = document.to_dict() or {}

            work_request['RequestID'] = document.id
            mark_overdue_request_denied(
                db.collection('WorkRequests').document(document.id),
                work_request
            )

            status = work_request.get('Status', 'Pending')
            if is_request_completed(work_request):
                work_request['DisplayStatus'] = 'Completed'
            elif status == 'Pending':
                work_request['DisplayStatus'] = 'Awaiting Review'
            else:
                work_request['DisplayStatus'] = status

            requests.append(work_request)

        # Newest requests first.
        requests.sort(
            key=lambda item: (
                item['CreatedAt'].timestamp()
                if hasattr(item.get('CreatedAt'), 'timestamp')
                else 0
            ),
            reverse=True
        )
        complaint_documents = db.collection('Complaints').stream()
        complaints = []
        for document in complaint_documents:
            complaint = document.to_dict() or {}
            complaint['ComplaintID'] = document.id
            complaints.append(complaint)
        complaints.sort(
            key=lambda item: (
                item['CreatedAt'].timestamp()
                if hasattr(item.get('CreatedAt'), 'timestamp')
                else 0
            ),
            reverse=True
        )
        complaints_by_request = {}
        for complaint in complaints:
            request_id = complaint.get('RequestID')
            if request_id:
                complaints_by_request.setdefault(str(request_id), complaint)
        for work_request in requests:
            work_request['Complaint'] = complaints_by_request.get(
                str(work_request['RequestID'])
            )

    except Exception:
        app.logger.exception("Firestore admin dashboard query failed.")

        return render_template(
            'admin_dashboard.html',
            requests=[],
            complaints=[],
            photos=[],
            expenses=[],
            expense_summary=summarize_expenses([]),
            revenue_requests=[],
            revenue_summary=summarize_revenue([]),
            finance_error='Unable to load completed and paid jobs.',
            today=date.today().isoformat(),
            services=SERVICES,
            error='Unable to load work requests. Please try again later.'
        ), 503
    try:
        photos = load_service_photos()
    except Exception:
        app.logger.exception("Loading work photos failed.")
        photos = []
    try:
        expenses = load_expenses()
        expense_error = None
    except Exception:
        app.logger.exception("Loading expenses failed.")
        expenses = []
        expense_error = 'Unable to load expenses right now.'
    try:
        revenue_requests = load_completed_paid_requests()
        finance_error = None
    except Exception:
        app.logger.exception("Loading completed and paid work requests failed.")
        revenue_requests = []
        finance_error = 'Unable to load completed and paid jobs right now.'
    return render_template(
        'admin_dashboard.html',
        requests=requests,
        complaints=complaints,
        photos=photos,
        expenses=expenses,
        expense_summary=summarize_expenses(expenses),
        expense_error=expense_error,
        revenue_requests=revenue_requests,
        revenue_summary=summarize_revenue(revenue_requests),
        finance_error=finance_error,
        today=date.today().isoformat(),
        services=SERVICES
    )


# UPDATE A WORK REQUEST
@app.route('/admin/request/<request_id>/update', methods=['POST'])
def update_work_request(request_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    request_ref = db.collection('WorkRequests').document(request_id)

    # Only allow these fields to be edited.
    editable_fields = [
        'FirstName',
        'LastName',
        'PhoneNumber',
        'Email',
        'Address',
        'City',
        'State',
        'ZipCode',
        'PreferredDate',
        'Service',
        'Description'
    ]

    updated_data = {}

    for field in editable_fields:
        updated_data[field] = (
            request.form.get(field, '').strip()
        )

    # Basic validation.
    if not updated_data['FirstName'] or not updated_data['LastName']:
        flash('Customer first and last names are required.')
        return redirect(url_for('admin_dashboard'))

    if not EMAIL_PATTERN.fullmatch(updated_data['Email']):
        flash('Please enter a valid email address.')
        return redirect(url_for('admin_dashboard'))

    if not re.fullmatch(r'[A-Z]{2}', updated_data['State'].upper()):
        flash('State must be a two-letter abbreviation.')
        return redirect(url_for('admin_dashboard'))

    if not re.fullmatch(r'\d{5}', updated_data['ZipCode']):
        flash('ZIP code must contain exactly 5 digits.')
        return redirect(url_for('admin_dashboard'))

    if updated_data['Service'] not in [
        'Powerwashing',
        'Yard Clean Up',
        'Junk Removal',
        'Home Improvement'
    ]:
        flash('Please select a valid service.')
        return redirect(url_for('admin_dashboard'))

    updated_data['State'] = updated_data['State'].upper()

    try:
        document = request_ref.get()

        if not document.exists:
            flash('Work request could not be found.')
            return redirect(url_for('admin_dashboard'))

        work_request = document.to_dict() or {}
        if work_request.get('Status') == 'Denied' or is_request_completed(work_request):
            flash('Denied or completed work requests can no longer be edited.')
            return redirect(url_for('admin_dashboard'))

        request_ref.update(updated_data)

        flash('Work request updated successfully.')

    except Exception:
        app.logger.exception('Work request update failed.')
        flash('Unable to update the work request.')

    return redirect(url_for('admin_dashboard'))



# ACCEPT OR DENY A WORK REQUEST
@app.route('/admin/request/<request_id>/status', methods=['POST'])
def update_work_request_status(request_id):

    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    new_status = request.form.get('status', '')

    if new_status not in ['Accepted', 'Denied']:
        flash('Invalid work request status.')
        return redirect(url_for('admin_dashboard'))

    # Approving a job sets what the customer pays (online or in person).
    price_cents = None
    if new_status == 'Accepted':
        price_cents = parse_amount_to_cents(request.form.get('Price'))
        if price_cents is None or price_cents < MIN_ONLINE_PAYMENT_CENTS:
            flash('Enter the price for this job (at least $0.50) before accepting it.')
            return redirect(url_for('admin_dashboard'))

    try:
        request_ref = db.collection('WorkRequests').document(request_id)

        document = request_ref.get()

        if not document.exists:
            flash('Work request could not be found.')
            return redirect(url_for('admin_dashboard'))

        work_request = document.to_dict() or {}
        old_status = work_request.get('Status', 'Pending')

        if is_request_completed(work_request):
            flash('Completed work requests can no longer be changed.')
            return redirect(url_for('admin_dashboard'))
        if old_status == 'Denied' and new_status == 'Accepted':
            flash('Denied work requests cannot be accepted or assigned a price.')
            return redirect(url_for('admin_dashboard'))

        if mark_overdue_request_denied(request_ref, work_request):
            flash('This request was past its preferred date and has been automatically denied.')
            return redirect(url_for('admin_dashboard'))

        if work_request.get('PaymentStatus') == 'Paid':
            flash('This job has already been paid for, so its status can\'t change here.')
            return redirect(url_for('admin_dashboard'))

        changes = {'Status': new_status}
        if price_cents is not None:
            changes['PriceCents'] = price_cents
            changes.setdefault('PaymentStatus', 'Unpaid')
            work_request['PriceCents'] = price_cents

        # Update Firestore first.
        request_ref.update(changes)

        flash(f'Work request successfully marked as {new_status}.')

        # Only send an email when the status actually changes.
        if old_status != new_status:

            email_sent = send_request_status_email(
                work_request,
                new_status
            )

            if not email_sent:
                flash(
                    'The request status was updated, but the customer notification email could not be sent.'
                )

    except Exception:
        app.logger.exception('Work request status update failed.')
        flash('Unable to update work request status.')

    return redirect(url_for('admin_dashboard'))


# CUSTOMER WORK REQUESTS
# Restored from before commit 1a92529, which removed these routes by accident
# while the templates still link to them.

CUSTOMER_SERVICE_NAMES = [service['name'] for service in SERVICES.values()]

CUSTOMER_STATUS_LABELS = {
    'Pending': 'Pending',
    'Accepted': 'Approved',
    'Denied': 'Denied',
}

# Fields a customer may change on their own request.
CUSTOMER_EDITABLE_FIELDS = (
    'FirstName', 'LastName', 'PhoneNumber', 'Email', 'Address',
    'City', 'State', 'ZipCode', 'PreferredDate', 'Service', 'Description'
)

# Once a job is approved, these are agreed with the business and stay fixed.
LOCKED_WHEN_APPROVED = ('Service', 'PreferredDate')


def load_customer_requests(user_id):
    """The customer's own work requests, newest first."""
    documents = db.collection('WorkRequests').where(
        'CustomerID', '==', str(user_id)
    ).stream()

    customer_requests = []
    for document in documents:
        work_request = document.to_dict() or {}
        work_request['RequestID'] = document.id
        mark_overdue_request_denied(document.reference, work_request)
        work_request['Status'] = work_request.get('Status', 'Pending')
        completed = is_request_completed(work_request)
        work_request['DashboardStatus'] = 'Completed' if completed else work_request['Status']
        work_request['DisplayStatus'] = (
            'Completed' if completed else CUSTOMER_STATUS_LABELS.get(
                work_request['Status'], work_request['Status']
            )
        )

        created_at = work_request.get('CreatedAt')
        if hasattr(created_at, 'strftime'):
            work_request['SubmittedDate'] = created_at.strftime('%b %d, %Y')
            work_request['SubmittedISO'] = created_at.date().isoformat()
        else:
            work_request['SubmittedDate'] = work_request.get(
                'SubmittedDate', 'Not available'
            )
        customer_requests.append(work_request)

    customer_requests.sort(
        key=lambda item: (
            item['CreatedAt'].timestamp()
            if hasattr(item.get('CreatedAt'), 'timestamp')
            else 0
        ),
        reverse=True
    )
    return customer_requests


def load_customer_complaints(user_id):
    """The customer's complaints, keyed by their work request ID."""
    documents = db.collection('Complaints').where(
        'CustomerID', '==', str(user_id)
    ).stream()
    return {
        complaint.get('RequestID'): complaint
        for document in documents
        for complaint in [document.to_dict() or {}]
    }


def is_request_completed(work_request, today=None):
    """Treat accepted requests as completed manually or the day after their scheduled date."""
    if work_request.get('Status') != 'Accepted':
        return False
    if work_request.get('ManuallyCompleted'):
        return True

    scheduled_date = work_request.get('PreferredDate')
    if isinstance(scheduled_date, datetime):
        scheduled_date = scheduled_date.date()
    elif not isinstance(scheduled_date, date):
        try:
            scheduled_date = date.fromisoformat(str(scheduled_date))
        except (TypeError, ValueError):
            return False

    return scheduled_date < (today or date.today())


def is_request_overdue(work_request, today=None):
    """Pending requests become denied the day after their preferred date."""
    if work_request.get('Status', 'Pending') != 'Pending':
        return False

    scheduled_date = work_request.get('PreferredDate')
    if isinstance(scheduled_date, datetime):
        scheduled_date = scheduled_date.date()
    elif not isinstance(scheduled_date, date):
        try:
            scheduled_date = date.fromisoformat(str(scheduled_date))
        except (TypeError, ValueError):
            return False

    return scheduled_date < (today or date.today())


def mark_overdue_request_denied(request_ref, work_request):
    if not is_request_overdue(work_request):
        return False

    request_ref.update({'Status': 'Denied'})
    work_request['Status'] = 'Denied'
    if not send_request_status_email(work_request, 'Denied'):
        app.logger.error('Could not send overdue request denial email for %s.',
                         work_request.get('RequestID', request_ref.id))
    return True


@app.route('/admin/request/<request_id>/complete', methods=['POST'])
def mark_work_request_completed(request_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    try:
        request_ref = db.collection('WorkRequests').document(request_id)
        document = request_ref.get()
        if not document.exists:
            flash('Work request could not be found.')
            return redirect(url_for('admin_dashboard'))

        work_request = document.to_dict() or {}
        if work_request.get('Status') != 'Accepted':
            flash('Only accepted work requests can be marked completed.')
            return redirect(url_for('admin_dashboard'))

        request_ref.update({
            'ManuallyCompleted': True,
            'CompletedAt': datetime.now(timezone.utc),
        })
        receipt_result = send_receipt_if_ready(request_ref)
        flash('Work request marked as completed.')
        if receipt_result == 'failed':
            flash('The job was completed, but the payment receipt email could not be sent. Check the email settings and retry later.')
    except Exception:
        app.logger.exception('Work request completion update failed.')
        flash('Unable to mark the work request as completed.')

    return redirect(url_for('admin_dashboard'))


def validate_customer_request(data, stored):
    """Returns {field: message} for every problem, so each shows by its field."""
    errors = {}

    for field, label in (('FirstName', 'First name'), ('LastName', 'Last name')):
        if not data[field]:
            errors[field] = f'{label} is required.'
        elif len(data[field]) > 25:
            errors[field] = f'{label} must be 25 characters or fewer.'

    if not EMAIL_PATTERN.fullmatch(data['Email']) or len(data['Email']) > 50:
        errors['Email'] = 'Enter a valid email address of 50 characters or fewer.'

    phone_digits = re.sub(r'\D', '', data['PhoneNumber'])
    if data['PhoneNumber'] and len(phone_digits) not in (10, 11):
        errors['PhoneNumber'] = 'Enter a 10 or 11 digit phone number, or leave it blank.'

    if not data['Address']:
        errors['Address'] = 'Street address is required.'
    elif len(data['Address']) > 30:
        errors['Address'] = 'Street address must be 30 characters or fewer.'

    if not data['City']:
        errors['City'] = 'City is required.'
    elif len(data['City']) > 25:
        errors['City'] = 'City must be 25 characters or fewer.'

    if not re.fullmatch(r'[A-Z]{2}', data['State']):
        errors['State'] = 'Use the two-letter state abbreviation, like NJ.'

    if not re.fullmatch(r'\d{5}', data['ZipCode']):
        errors['ZipCode'] = 'ZIP code must be exactly 5 digits.'

    if data['Service'] not in CUSTOMER_SERVICE_NAMES:
        errors['Service'] = 'Choose one of the listed services.'

    if not data['Description']:
        errors['Description'] = 'Tell us a little about the job.'

    try:
        preferred = date.fromisoformat(data['PreferredDate'])
        # A date that is already on the request may be in the past by now;
        # only a newly chosen date has to be today or later.
        if data['PreferredDate'] != stored.get('PreferredDate') and preferred < date.today():
            errors['PreferredDate'] = 'Choose today or a later date.'
    except ValueError:
        errors['PreferredDate'] = 'Choose a preferred date.'

    if stored.get('Status') == 'Accepted':
        for field in LOCKED_WHEN_APPROVED:
            if data[field] != stored.get(field, ''):
                errors[field] = 'This job is already approved. Call us to change it.'

    return errors


def render_customer_dashboard(**extra):
    return render_template(
        'customer_dashboard.html',
        services=CUSTOMER_SERVICE_NAMES,
        today=date.today().isoformat(),
        locked_fields=LOCKED_WHEN_APPROVED,
        online_payments=online_payments_ready(),
        **extra
    )


@app.route('/my-requests')
def customer_dashboard():
    user_id = session.get('user_id')
    if session.get('role') != 'customer' or not user_id:
        flash('Please log in to view your work requests.')
        return redirect(url_for('login'))

    try:
        customer_requests = load_customer_requests(user_id)
        customer_complaints = load_customer_complaints(user_id)
    except Exception:
        app.logger.exception('Loading customer work requests failed.')
        return render_customer_dashboard(
            requests=[],
            complaints={},
            error='Unable to load your work requests. Please try again later.'
        ), 503

    return render_customer_dashboard(
        requests=customer_requests,
        complaints=customer_complaints,
        selected_id=request.args.get('selected', '')
    )


@app.route('/my-requests/<request_id>/complaint', methods=['POST'])
def submit_job_complaint(request_id):
    user_id = session.get('user_id')
    if session.get('role') != 'customer' or not user_id:
        flash('Please log in to submit a complaint.')
        return redirect(url_for('login'))

    uploaded_photos = [
        photo for photo in request.files.getlist('ComplaintPhotos')
        if photo and photo.filename
    ]
    if len(uploaded_photos) > MAX_COMPLAINT_PHOTOS:
        flash(f'Please attach no more than {MAX_COMPLAINT_PHOTOS} photos.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    description = request.form.get('Complaint', '').strip()
    if len(description) < 10 or len(description) > 2000:
        flash('Please describe the issue in 10 to 2,000 characters.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    try:
        request_ref = db.collection('WorkRequests').document(request_id)
        work_request_doc = request_ref.get()
        work_request = (work_request_doc.to_dict() or {}) if work_request_doc.exists else None
        if work_request is None or str(work_request.get('CustomerID')) != str(user_id):
            flash('That completed job could not be found.')
            return redirect(url_for('customer_dashboard'))

        if not is_request_completed(work_request):
            flash('You can submit a complaint after the job is completed.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        complaint_images = []
        for photo in uploaded_photos:
            image_data = shrink_photo(
                photo,
                max_bytes=MAX_COMPLAINT_PHOTO_BYTES
            )
            if image_data is None:
                flash('Please upload JPG, PNG, or WEBP photos that can be resized below 250 KB each.')
                return redirect(url_for('customer_dashboard', selected=request_id))
            complaint_images.append(image_data)

        complaint = {
            'RequestID': request_id,
            'CustomerID': str(user_id),
            'CustomerName': (
                f"{work_request.get('FirstName', '')} "
                f"{work_request.get('LastName', '')}"
            ).strip(),
            'CustomerEmail': work_request.get('Email', ''),
            'CustomerPhone': work_request.get('PhoneNumber', ''),
            'Service': work_request.get('Service', ''),
            'Address': ', '.join(filter(None, (
                work_request.get('Address', ''),
                work_request.get('City', ''),
                work_request.get('State', ''),
                work_request.get('ZipCode', '')
            ))),
            'Description': description,
            'Images': complaint_images,
            'Status': 'Open',
            'CreatedAt': firestore.SERVER_TIMESTAMP
        }
        complaint_ref = db.collection('Complaints').document(request_id)
        complaint_ref.create(complaint)
    except AlreadyExists:
        flash('A complaint has already been submitted for this job.')
        return redirect(url_for('customer_dashboard', selected=request_id))
    except Exception:
        app.logger.exception('Customer job complaint submission failed.')
        flash('Unable to submit your complaint. Please try again.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    email_sent = send_new_complaint_email(complaint)
    flash('Your complaint has been submitted.', 'success')
    if not email_sent:
        flash('Your complaint was saved, but the admin notification email could not be sent.')
    return redirect(url_for('customer_dashboard', selected=request_id))


@app.route('/my-requests/<request_id>/complaint/photos/<int:image_index>')
def complaint_photo(request_id, image_index):
    user_id = session.get('user_id')
    role = session.get('role')
    if role != 'admin' and (role != 'customer' or not user_id):
        flash('Please log in to view complaint photos.')
        return redirect(url_for('login'))

    complaint_doc = db.collection('Complaints').document(request_id).get()
    if not complaint_doc.exists:
        abort(404)

    complaint = complaint_doc.to_dict() or {}
    if role == 'customer' and str(complaint.get('CustomerID')) != str(user_id):
        abort(404)

    images = complaint.get('Images', [])
    if not isinstance(images, list) or not 0 <= image_index < len(images):
        abort(404)

    response = Response(bytes(images[image_index]), mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.route('/my-requests/<request_id>/complaint/update', methods=['POST'])
def update_job_complaint(request_id):
    user_id = session.get('user_id')
    if session.get('role') != 'customer' or not user_id:
        flash('Please log in to edit a complaint.')
        return redirect(url_for('login'))

    description = request.form.get('Complaint', '').strip()
    if len(description) < 10 or len(description) > 2000:
        flash('Please describe the issue in 10 to 2,000 characters.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    uploaded_photos = [
        photo for photo in request.files.getlist('ComplaintPhotos')
        if photo and photo.filename
    ]
    if len(uploaded_photos) > MAX_COMPLAINT_PHOTOS:
        flash(f'Please attach no more than {MAX_COMPLAINT_PHOTOS} new photos.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    try:
        complaint_ref = db.collection('Complaints').document(request_id)
        complaint_doc = complaint_ref.get()
        complaint = (
            (complaint_doc.to_dict() or {})
            if complaint_doc.exists
            else None
        )
        if complaint is None or str(complaint.get('CustomerID')) != str(user_id):
            flash('That complaint could not be found.')
            return redirect(url_for('customer_dashboard'))

        existing_images = complaint.get('Images', [])
        if not isinstance(existing_images, list):
            app.logger.error('Complaint %s has invalid image data.', request_id)
            flash('Unable to edit your complaint. Please contact us for help.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        remove_values = request.form.getlist('RemoveComplaintImages')
        try:
            remove_indices = {int(value) for value in remove_values}
        except ValueError:
            flash('Unable to update the selected complaint photos.')
            return redirect(url_for('customer_dashboard', selected=request_id))
        if any(index < 0 or index >= len(existing_images) for index in remove_indices):
            flash('Unable to update the selected complaint photos.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        complaint_images = [
            image for index, image in enumerate(existing_images)
            if index not in remove_indices
        ]
        if len(complaint_images) + len(uploaded_photos) > MAX_COMPLAINT_PHOTOS:
            flash(f'Your complaint can include no more than {MAX_COMPLAINT_PHOTOS} photos.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        for photo in uploaded_photos:
            image_data = shrink_photo(
                photo,
                max_bytes=MAX_COMPLAINT_PHOTO_BYTES
            )
            if image_data is None:
                flash('Please upload JPG, PNG, or WEBP photos that can be resized below 250 KB each.')
                return redirect(url_for('customer_dashboard', selected=request_id))
            complaint_images.append(image_data)

        complaint_ref.update({
            'Description': description,
            'Images': complaint_images,
            'UpdatedAt': firestore.SERVER_TIMESTAMP
        })
    except Exception:
        app.logger.exception('Updating customer job complaint failed.')
        flash('Unable to update your complaint. Please try again.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    flash('Your complaint has been updated.', 'success')
    return redirect(url_for('customer_dashboard', selected=request_id))


@app.route('/admin/complaints/<request_id>/resolve', methods=['POST'])
def resolve_job_complaint(request_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    try:
        complaint_ref = db.collection('Complaints').document(request_id)
        complaint_doc = complaint_ref.get()
        if not complaint_doc.exists:
            flash('That complaint could not be found.')
            return redirect(url_for('admin_dashboard'))

        complaint = complaint_doc.to_dict() or {}
        if str(complaint.get('Status', 'Open')).lower() == 'resolved':
            flash('This complaint is already resolved.')
            return redirect(url_for('admin_dashboard'))

        complaint_ref.update({
            'Status': 'Resolved',
            'ResolvedAt': firestore.SERVER_TIMESTAMP
        })
    except Exception:
        app.logger.exception('Resolving customer job complaint failed.')
        flash('Unable to resolve the complaint. Please try again.')
        return redirect(url_for('admin_dashboard'))

    flash('Complaint marked as resolved.', 'success')
    return redirect(url_for('admin_dashboard'))


@app.route('/my-requests/<request_id>/update', methods=['POST'])
def update_customer_work_request(request_id):
    user_id = session.get('user_id')
    if session.get('role') != 'customer' or not user_id:
        flash('Please log in to update your work request.')
        return redirect(url_for('login'))

    updated_data = {
        field: request.form.get(field, '').strip()
        for field in CUSTOMER_EDITABLE_FIELDS
    }
    updated_data['Email'] = updated_data['Email'].lower()
    updated_data['State'] = updated_data['State'].upper()

    try:
        request_ref = db.collection('WorkRequests').document(request_id)
        document = request_ref.get()
        work_request = (document.to_dict() or {}) if document.exists else None

        # Someone else's request looks exactly like a missing one.
        if work_request is None or str(work_request.get('CustomerID')) != str(user_id):
            flash('That work request could not be found.')
            return redirect(url_for('customer_dashboard'))

        status = work_request.get('Status', 'Pending')
        if status not in ('Pending', 'Accepted'):
            flash('This request can no longer be changed.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        work_request['Status'] = status
        errors = validate_customer_request(updated_data, work_request)
        if errors:
            # Show the form again with what they typed and each error by its field.
            return render_customer_dashboard(
                requests=load_customer_requests(user_id),
                selected_id=request_id,
                edit_request_id=request_id,
                edit_values=updated_data,
                edit_errors=errors
            ), 400

        request_ref.update(updated_data)
        flash('Your request has been updated.', 'success')
    except Exception:
        app.logger.exception('Customer work request update failed.')
        flash('Unable to update your work request. Please try again.')

    return redirect(url_for('customer_dashboard', selected=request_id))


@app.route('/my-requests/<request_id>/withdraw', methods=['POST'])
def withdraw_customer_work_request(request_id):
    user_id = session.get('user_id')
    if session.get('role') != 'customer' or not user_id:
        flash('Please log in to manage your work requests.')
        return redirect(url_for('login'))

    try:
        request_ref = db.collection('WorkRequests').document(request_id)
        document = request_ref.get()
        work_request = (document.to_dict() or {}) if document.exists else None

        if work_request is None or str(work_request.get('CustomerID')) != str(user_id):
            flash('That work request could not be found.')
            return redirect(url_for('customer_dashboard'))

        # Once we've approved or denied a job, it stays on record.
        if work_request.get('Status', 'Pending') != 'Pending':
            flash('Only requests we haven\'t reviewed yet can be withdrawn. Call us about this one.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        request_ref.delete()
        flash('Request withdrawn.', 'success')
    except Exception:
        app.logger.exception('Customer work request withdraw failed.')
        flash('Unable to withdraw your request. Please try again.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    return redirect(url_for('customer_dashboard'))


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


def load_own_request(request_id, user_id):
    """(document reference, data) for the customer's own request, or (None, None)."""
    request_ref = db.collection('WorkRequests').document(request_id)
    document = request_ref.get()
    work_request = (document.to_dict() or {}) if document.exists else None
    if work_request is None or str(work_request.get('CustomerID')) != str(user_id):
        return None, None
    return request_ref, work_request


def payment_problem(work_request):
    """Why this request can't be paid right now, or None if it can."""
    if work_request.get('Status') != 'Accepted' or not work_request.get('ManuallyCompleted'):
        return 'You can pay once the job has been completed.'
    if work_request.get('PaymentStatus') == 'Paid':
        return 'This job is already paid for. Thank you!'
    if not isinstance(work_request.get('PriceCents'), int):
        return 'We haven\'t set a price for this job yet. Call us and we\'ll sort it out.'
    return None


def send_receipt_if_ready(request_ref):
    """Send a payment receipt once after Firestore confirms the payment."""
    transaction = db.transaction()

    @firestore.transactional
    def claim_receipt(transaction):
        document = request_ref.get(transaction=transaction)
        if not document.exists:
            return 'not_ready'

        work_request = document.to_dict() or {}
        if work_request.get('PaymentStatus') != 'Paid':
            return 'not_ready'

        # A receipt is sent only after the job is explicitly completed and paid.
        if (work_request.get('Status') not in ('Accepted', 'Completed')
                or not work_request.get('ManuallyCompleted')):
            return 'not_ready'

        receipt_status = work_request.get('ReceiptStatus', '')
        if receipt_status == 'Sent':
            return 'already_sent'
        if receipt_status == 'Sending':
            return 'already_sending'

        transaction.update(request_ref, {
            'ReceiptStatus': 'Sending',
            'ReceiptAttemptAt': datetime.now(timezone.utc),
        })
        return 'claimed'

    try:
        claim_status = claim_receipt(transaction)
    except Exception:
        app.logger.exception('Unable to claim payment receipt.')
        return 'failed'

    if claim_status != 'claimed':
        return claim_status

    try:
        document = request_ref.get()
        work_request = document.to_dict() or {}
        email_sent = send_payment_receipt_email(work_request, request_ref.id)
        request_ref.update({
            'ReceiptStatus': 'Sent' if email_sent else 'Failed',
            'ReceiptSentAt': datetime.now(timezone.utc) if email_sent else None,
        })
        return 'sent' if email_sent else 'failed'
    except Exception:
        app.logger.exception('Sending payment receipt failed.')
        try:
            request_ref.update({'ReceiptStatus': 'Failed'})
        except Exception:
            app.logger.exception('Unable to update receipt status after email failure.')
        return 'failed'


def mark_request_paid(request_id, checkout_session):
    """Record a finished Stripe Checkout payment and send its receipt once."""
    if checkout_session.get('payment_status') != 'paid':
        return False

    metadata = checkout_session.get('metadata') or {}
    if metadata.get('request_id') != request_id:
        return False

    request_ref = db.collection('WorkRequests').document(request_id)
    document = request_ref.get()
    if not document.exists:
        return False

    work_request = document.to_dict() or {}
    if (work_request.get('Status') not in ('Accepted', 'Completed')
            or not work_request.get('ManuallyCompleted')):
        app.logger.warning(
            'Stripe payment for request %s was attempted before job completion.',
            request_id
        )
        return False

    if work_request.get('PaymentStatus') == 'Paid':
        send_receipt_if_ready(request_ref)
        return True

    expected_amount = work_request.get('PriceCents')
    paid_amount = checkout_session.get('amount_total')
    if not isinstance(expected_amount, int) or paid_amount != expected_amount:
        app.logger.error(
            'Stripe amount mismatch for request %s; payment was not recorded.',
            request_id
        )
        return False

    request_ref.update({
        'PaymentStatus': 'Paid',
        'PaymentMethod': 'Online',
        'AmountPaidCents': paid_amount,
        'PaidAt': datetime.now(timezone.utc),
        'StripeSessionID': checkout_session.get('id'),
        'StripePaymentIntent': checkout_session.get('payment_intent') or '',
    })

    send_receipt_if_ready(request_ref)
    return True


def customer_required():
    user_id = session.get('user_id')
    if session.get('role') != 'customer' or not user_id:
        return None
    return user_id


@app.route('/my-requests/<request_id>/pay', methods=['POST'])
def pay_online(request_id):
    user_id = customer_required()
    if not user_id:
        flash('Please log in to pay for your job.')
        return redirect(url_for('login'))

    try:
        request_ref, work_request = load_own_request(request_id, user_id)
    except Exception:
        app.logger.exception('Loading work request for payment failed.')
        flash('We couldn\'t start your payment. Please try again.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    if work_request is None:
        flash('That work request could not be found.')
        return redirect(url_for('customer_dashboard'))

    problem = payment_problem(work_request)
    if problem:
        flash(problem)
        return redirect(url_for('customer_dashboard', selected=request_id))

    if not online_payments_ready():
        flash('Online payment isn\'t set up yet. You can pay in person, or call us.')
        return redirect(url_for('customer_dashboard', selected=request_id))

    service_name = work_request.get('Service', 'Work request')
    address = work_request.get('Address', '')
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
                        'name': f'{service_name} - Universal Power Washing',
                        'description': address or None,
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
        return redirect(url_for('customer_dashboard', selected=request_id))

    return redirect(checkout.url, code=303)


@app.route('/my-requests/<request_id>/payment-complete')
def payment_complete(request_id):
    """Where Stripe sends the customer back after paying."""
    user_id = customer_required()
    if not user_id:
        flash('Please log in to see your payment.')
        return redirect(url_for('login'))

    session_id = request.args.get('session_id', '')
    try:
        _, work_request = load_own_request(request_id, user_id)
        if work_request is None:
            flash('That work request could not be found.')
            return redirect(url_for('customer_dashboard'))

        if work_request.get('PaymentStatus') == 'Paid':
            receipt_result = send_receipt_if_ready(
                db.collection('WorkRequests').document(request_id)
            )
            flash('Payment received. Thank you!', 'success')
            if receipt_result == 'failed':
                flash('Your payment is recorded, but the receipt email could not be sent yet.')
            return redirect(url_for('customer_dashboard', selected=request_id))

        checkout = stripe.checkout.Session.retrieve(session_id).to_dict()
        if mark_request_paid(request_id, checkout):
            flash('Payment received. Thank you!', 'success')
        else:
            flash('Your payment hasn\'t gone through yet. If you were charged, it will show here shortly.')
    except Exception:
        app.logger.exception('Checking Stripe payment failed.')
        flash('We couldn\'t confirm your payment yet. If you were charged, it will show here shortly.')

    return redirect(url_for('customer_dashboard', selected=request_id))


@app.route('/stripe/webhook', methods=['POST'])
def stripe_webhook():
    """Stripe tells us about finished payments here, even if the customer closed the tab."""
    if not STRIPE_WEBHOOK_SECRET:
        abort(404)

    payload = request.get_data()
    try:
        stripe.Webhook.construct_event(
            payload, request.headers.get('Stripe-Signature', ''), STRIPE_WEBHOOK_SECRET
        )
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
def choose_pay_in_person(request_id):
    user_id = customer_required()
    if not user_id:
        flash('Please log in to manage your work requests.')
        return redirect(url_for('login'))

    try:
        request_ref, work_request = load_own_request(request_id, user_id)
        if work_request is None:
            flash('That work request could not be found.')
            return redirect(url_for('customer_dashboard'))

        problem = payment_problem(work_request)
        if problem:
            flash(problem)
        else:
            request_ref.update({'PaymentMethod': 'In person'})
            flash('Got it. You\'ll pay when we do the job.', 'success')
    except Exception:
        app.logger.exception('Choosing in-person payment failed.')
        flash('Unable to save your choice. Please try again.')

    return redirect(url_for('customer_dashboard', selected=request_id))


@app.route('/admin/request/<request_id>/price', methods=['POST'])
def update_request_price(request_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    price_cents = parse_amount_to_cents(request.form.get('Price'))
    if price_cents is None or price_cents < MIN_ONLINE_PAYMENT_CENTS:
        flash('Enter a price of at least $0.50.')
        return redirect(url_for('admin_dashboard'))

    try:
        request_ref = db.collection('WorkRequests').document(request_id)
        document = request_ref.get()
        work_request = (document.to_dict() or {}) if document.exists else None
        if work_request is None:
            flash('Work request could not be found.')
        elif work_request.get('PaymentStatus') == 'Paid':
            flash('This job is already paid for, so its price can\'t change.')
        else:
            request_ref.update({'PriceCents': price_cents})
            flash(f'Price updated to {format_cents(price_cents)}.')
    except Exception:
        app.logger.exception('Updating job price failed.')
        flash('Unable to update the price.')

    return redirect(url_for('admin_dashboard'))


@app.route('/admin/request/<request_id>/mark-paid', methods=['POST'])
def mark_paid_in_person(request_id):
    if session.get('role') != 'admin':
        flash('You must be logged in as an admin.')
        return redirect(url_for('login'))

    try:
        request_ref = db.collection('WorkRequests').document(request_id)
        document = request_ref.get()
        work_request = (document.to_dict() or {}) if document.exists else None
        if work_request is None:
            flash('Work request could not be found.')
        elif (work_request.get('Status') != 'Accepted'
              or not work_request.get('ManuallyCompleted')
              or not isinstance(work_request.get('PriceCents'), int)):
            flash('Only completed, approved jobs with a price can be marked paid.')
        elif work_request.get('PaymentStatus') == 'Paid':
            receipt_result = send_receipt_if_ready(request_ref)
            flash('This job is already marked paid.')
            if receipt_result == 'failed':
                flash('The payment receipt email could not be sent. Please check the email settings and try again.')
        else:
            request_ref.update({
                'PaymentStatus': 'Paid',
                'PaymentMethod': 'In person',
                'AmountPaidCents': work_request['PriceCents'],
                'PaidAt': datetime.now(timezone.utc),
            })
            receipt_result = send_receipt_if_ready(request_ref)
            flash(f'Marked {format_cents(work_request["PriceCents"])} as paid in person.')
            if receipt_result == 'failed':
                flash('Payment was recorded, but the receipt email could not be sent. Check the email settings and retry later.')
    except Exception:
        app.logger.exception('Marking job paid failed.')
        flash('Unable to mark this job paid.')

    return redirect(url_for('admin_dashboard'))


# PROFILE
@app.route('/profile')
def profile():

    user_id = session.get('user_id')

    if not user_id:
        flash('Please log in to view your profile.')
        return redirect(url_for('login'))

    customer_document = CUSTOMERS.document(str(user_id)).get()

    if not customer_document.exists:

        session.clear()

        flash('Customer account not found.')
        return redirect(url_for('login'))

    customer = customer_document.to_dict()

    customer['CustomerID'] = customer_document.id

    return render_template(
        'profile.html',
        customer=customer
    )


# UPDATE PROFILE
@app.route('/update_profile', methods=['POST'])
def update_profile():

    user_id = session.get('user_id')

    if not user_id:
        flash('Please log in to update your profile.')
        return redirect(url_for('login'))

    first_name = request.form.get('FirstName', '').strip()
    last_name = request.form.get('LastName', '').strip()
    email = request.form.get('Email', '').strip().lower()
    phone = request.form.get('PhoneNumber', '').strip()
    phone_digits = re.sub(r'\D', '', phone)
    address = request.form.get('Address', '').strip()
    city = request.form.get('City', '').strip()
    state = request.form.get('State', '').strip().upper()
    zipcode = request.form.get('ZipCode', '').strip()

    # VALIDATION

    if not first_name or not last_name or not email:
        flash('First name, last name, and email are required.')
        return redirect(url_for('profile'))

    if len(first_name) > 25 or len(last_name) > 25:
        flash('First and last names must be 25 characters or fewer.')
        return redirect(url_for('profile'))

    if len(email) > 50 or not EMAIL_PATTERN.fullmatch(email):
        flash('Please enter a valid email address.')
        return redirect(url_for('profile'))

    if len(address) > 30 or len(city) > 25:
        flash('Address or city exceeds the allowed length.')
        return redirect(url_for('profile'))

    if state and not re.fullmatch(r'[A-Z]{2}', state):
        flash('State must be a two-letter abbreviation.')
        return redirect(url_for('profile'))

    if phone and not re.fullmatch(r'\d{10,11}', phone_digits):
        flash('Please enter a valid 10 or 11 digit phone number.')
        return redirect(url_for('profile'))

    if zipcode and not re.fullmatch(r'\d{5}', zipcode):
        flash('ZIP code must contain exactly 5 digits.')
        return redirect(url_for('profile'))

    customer_ref = CUSTOMERS.document(str(user_id))

    try:

        customer_document = customer_ref.get()

        if not customer_document.exists:
            session.clear()
            flash('Customer account not found.')
            return redirect(url_for('login'))

        # CHECK FOR DUPLICATE EMAIL

        existing_customers = CUSTOMERS.where(
            'Email', '==', email
        ).limit(2).stream()

        for customer in existing_customers:

            if customer.id != str(user_id):
                flash('That email address is already in use.')
                return redirect(url_for('profile'))

        # UPDATE FIRESTORE DOCUMENT

        customer_ref.update({

            'FirstName': first_name,
            'LastName': last_name,
            'Email': email,
            'PhoneNumber': phone_digits or None,
            'Address': address or None,
            'City': city or None,
            'State': state or None,
            'ZipCode': zipcode or None
        })

        session['first_name'] = first_name
        session['last_name'] = last_name

        flash('Your profile has been updated successfully.')

    except Exception:

        app.logger.exception("Firestore profile update failed.")

        flash('Unable to update your profile. Please try again.')

    return redirect(url_for('profile'))


# REQUEST WORK
@app.route('/request_work', methods=['GET', 'POST'])
def request_work():

    user_id = session.get('user_id')

    # Make sure the customer is logged in
    if not user_id:
        flash('Please log in to request work.')
        return redirect(url_for('login'))

    # Retrieve the customer's account from Firestore
    customer_document = CUSTOMERS.document(str(user_id)).get()

    if not customer_document.exists:
        session.clear()
        flash('Customer account not found.')
        return redirect(url_for('login'))

    customer = customer_document.to_dict()
    customer['CustomerID'] = customer_document.id

    # Available services
    services = [
        'Powerwashing',
        'Yard Clean Up',
        'Junk Removal',
        'Home Improvement'
    ]

    if request.method == 'POST':

        service = request.form.get('Service', '').strip()
        preferred_date = request.form.get('PreferredDate', '').strip()
        description = request.form.get('Description', '').strip()

        # Request-specific property address
        address = request.form.get('Address', '').strip()
        city = request.form.get('City', '').strip()
        state = request.form.get('State', '').strip().upper()
        zipcode = request.form.get('ZipCode', '').strip()

        # Request-specific contact information
        first_name = request.form.get('FirstName', '').strip()
        last_name = request.form.get('LastName', '').strip()
        email = request.form.get('Email', '').strip().lower()
        phone = request.form.get('PhoneNumber', '').strip()

        # VALIDATION
        if service not in services:
            flash('Please select a valid service.')
            return render_template(
                'request_work.html',
                customer=customer,
                services=services
            )

        if not preferred_date or not description:
            flash('Please enter a preferred date and job description.')
            return render_template(
                'request_work.html',
                customer=customer,
                services=services
            )

        if not address or not city or not state or not zipcode:
            flash('Please complete the property address.')
            return render_template(
                'request_work.html',
                customer=customer,
                services=services
            )

        if not re.fullmatch(r'[A-Z]{2}', state):
            flash('Please enter a valid two-letter state abbreviation.')
            return render_template(
                'request_work.html',
                customer=customer,
                services=services
            )

        if not re.fullmatch(r'\d{5}', zipcode):
            flash('Please enter a valid 5-digit ZIP code.')
            return render_template(
                'request_work.html',
                customer=customer,
                services=services
            )

        if not first_name or not last_name or not email:
            flash('Please complete your contact information.')
            return render_template(
                'request_work.html',
                customer=customer,
                services=services
            )

        # SAVE WORK REQUEST
        work_request_data = {
            'CustomerID': customer_document.id,

            'Service': service,
            'PreferredDate': preferred_date,
            'Description': description,

            # This address belongs to the work request only.
            # It does NOT update the Customer collection.
            'Address': address,
            'City': city,
            'State': state,
            'ZipCode': zipcode,

            # Contact information saved with this request
            'FirstName': first_name,
            'LastName': last_name,
            'Email': email,
            'PhoneNumber': phone,

            'Status': 'Pending',
            'CreatedAt': firestore.SERVER_TIMESTAMP
        }

        try:
            WORK_REQUESTS = db.collection('WorkRequests')

            _, new_request = WORK_REQUESTS.add(work_request_data)

            # Notify administrators about the new request.
            email_sent = send_new_request_email(work_request_data)

            flash("Request sent. We'll review it and get back to you with a quote.", 'success')

            if not email_sent:
                flash('Your request was saved, but the admin notification email could not be sent.')

            # Land on the new request so the customer sees it waiting for review.
            return redirect(url_for('customer_dashboard', selected=new_request.id))

        except Exception:
            app.logger.exception("Work request submission failed.")

            flash('Unable to submit your request. Please try again.')

    return render_template(
        'request_work.html',
        customer=customer,
        services=services
    )


# CHANGE PASSWORD
@app.route('/change_password', methods=['POST'])
def change_password():

    user_id = session.get('user_id')

    if not user_id:
        flash('Please log in to change your password.')
        return redirect(url_for('login'))

    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    # VALIDATION

    if not current_password or not new_password or not confirm_password:
        flash('Please complete all password fields.')
        return redirect(url_for('profile'))

    if len(new_password) < 8:
        flash('Your new password must be at least 8 characters long.')
        return redirect(url_for('profile'))

    if new_password != confirm_password:
        flash('The new passwords do not match.')
        return redirect(url_for('profile'))

    customer_ref = CUSTOMERS.document(str(user_id))

    try:

        customer_document = customer_ref.get()

        if not customer_document.exists:

            session.clear()

            flash('Customer account not found.')
            return redirect(url_for('login'))

        customer = customer_document.to_dict()

        stored_password = customer.get('Password', '')

        if not isinstance(stored_password, str) or not check_password_hash(
            stored_password, current_password
        ):

            flash('Your current password is incorrect.')
            return redirect(url_for('profile'))

        # HASH NEW PASSWORD

        hashed_password = generate_password_hash(new_password)

        customer_ref.update({
            'Password': hashed_password
        })

        flash('Your password has been changed successfully.')

    except Exception:

        app.logger.exception("Firestore password update failed.")

        flash('Unable to change your password. Please try again.')

    return redirect(url_for('profile'))


# LOGOUT
@app.route('/logout', methods=['POST'])
def logout():

    session.clear()

    flash('You have been signed out.', 'success')

    return redirect(url_for('home'))


# RUN APPLICATION
if __name__ == '__main__':
    # Port 5000 is taken by macOS AirPlay Receiver, which answers localhost:5000 with a blank page.
    app.run(debug=True, port=int(os.environ.get('PORT', 5001)))