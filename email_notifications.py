"""Email notifications, sent through Gmail.

Settings (in .env): EMAIL_ADDRESS, EMAIL_APP_PASSWORD, and
ADMIN_NOTIFICATION_EMAILS (comma-separated) for who hears about new requests and complaints.
"""
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage

BUSINESS = 'Universal Power Washing'


def send_email(recipients, subject, body):
    """Send one email. Returns False (and logs why) if it could not be sent."""
    sender = os.environ.get('EMAIL_ADDRESS')
    password = os.environ.get('EMAIL_APP_PASSWORD')
    if not sender or not password:
        logging.error('Email credentials are not configured.')
        return False

    if isinstance(recipients, str):
        recipients = [recipients]
    recipients = [email.strip() for email in recipients if email and email.strip()]
    if not recipients:
        logging.error('No email recipients configured.')
        return False

    message = EmailMessage()
    message['Subject'], message['From'], message['To'] = subject, sender, ', '.join(recipients)
    message.set_content(body)
    try:
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, context=ssl.create_default_context(), timeout=15) as server:
            server.login(sender, password.replace(' ', ''))
            server.send_message(message)
        return True
    except Exception:
        logging.exception('Email delivery failed.')
        return False


def admin_emails():
    return os.environ.get('ADMIN_NOTIFICATION_EMAILS', '').split(',')


def send_new_request_email(work_request):
    """Tell the admins a customer sent a work request."""
    get = work_request.get
    return send_email(admin_emails(), f'New Work Request - {BUSINESS}', f"""A new work request has been submitted.

Customer: {get('FirstName', '')} {get('LastName', '')}
Email: {get('Email', '')}
Phone: {get('PhoneNumber', '')}
Service: {get('Service', '')}
Preferred Date: {get('PreferredDate', '')}
Address: {get('Address', '')}
{get('City', '')}, {get('State', '')} {get('ZipCode', '')}

Description:
{get('Description', '')}

Please log in to the admin dashboard to review this request.
""")


def send_new_complaint_email(complaint):
    """Tell the admins a customer reported a problem with a completed job."""
    get = complaint.get
    return send_email(admin_emails(), f'New Customer Complaint - {BUSINESS}', f"""A customer has submitted a complaint about a completed job.

Customer: {get('CustomerName', '')}
Email: {get('CustomerEmail', '')}
Phone: {get('CustomerPhone', '')}
Service: {get('Service', '')}
Address: {get('Address', '')}
Work request ID: {get('RequestID', '')}

Complaint:
{get('Description', '')}

Please log in to the admin dashboard to review this complaint.
""")


STATUS_EMAILS = {
    'Accepted': ('Your Work Request Has Been Accepted!',
                 f'Good news! Your work request has been accepted by {BUSINESS}.'),
    'Denied': ('Update Regarding Your Work Request',
               'Unfortunately, we are unable to accept your work request at this time.'),
}


def send_request_status_email(work_request, status):
    """Tell the customer their request was accepted (with its price) or denied."""
    if status not in STATUS_EMAILS:
        return False
    subject, message = STATUS_EMAILS[status]
    price = work_request.get('PriceCents')
    price_line = (f'Price: ${price / 100:,.2f}\nYou can pay online or choose to pay in person under My requests.\n'
                  if status == 'Accepted' and isinstance(price, int) else '')
    return send_email(work_request.get('Email', ''), subject, f"""Hello {work_request.get('FirstName', 'Customer')},

{message}

Service: {work_request.get('Service', '')}
{price_line}
Thank you for choosing {BUSINESS}!

{BUSINESS}
""")
