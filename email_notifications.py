
import os
import smtplib
import logging
import ssl
from email.message import EmailMessage


def send_email(recipients, subject, body):
    """Send an email through Gmail SMTP."""

    sender = os.environ.get('EMAIL_ADDRESS')
    password = os.environ.get('EMAIL_APP_PASSWORD')

    if not sender or not password:
        logging.error('Email credentials are not configured.')
        return False

    if isinstance(recipients, str):
        recipients = [recipients]

    recipients = [
        email.strip() for email in recipients
        if email and email.strip()
    ]

    if not recipients:
        logging.error('No email recipients configured.')
        return False

    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = sender
    message['To'] = ', '.join(recipients)
    message.set_content(body)

    try:
        with smtplib.SMTP_SSL(
            'smtp.gmail.com',
            465,
            context=ssl.create_default_context(),
            timeout=15
        ) as server:

            server.login(sender, password.replace(' ', ''))
            server.send_message(message)

        return True

    except Exception:
        logging.exception('Email delivery failed.')
        return False


def send_new_request_email(work_request):
    """Notify administrators when a customer submits a request."""

    admin_emails = os.environ.get(
        'ADMIN_NOTIFICATION_EMAILS', ''
    ).split(',')

    subject = 'New Work Request - Universal Power Washing'

    body = f"""
A new work request has been submitted.

Customer: {work_request.get('FirstName', '')} {work_request.get('LastName', '')}

Email: {work_request.get('Email', '')}

Phone: {work_request.get('PhoneNumber', '')}

Service: {work_request.get('Service', '')}

Preferred Date: {work_request.get('PreferredDate', '')}

Address: {work_request.get('Address', '')}
{work_request.get('City', '')}, {work_request.get('State', '')} {work_request.get('ZipCode', '')}

Description:
{work_request.get('Description', '')}

Please log in to the admin dashboard to review this request.
"""

    return send_email(admin_emails, subject, body)


def send_new_complaint_email(complaint):
    """Notify administrators when a customer reports a completed-job issue."""

    admin_emails = os.environ.get(
        'ADMIN_NOTIFICATION_EMAILS', ''
    ).split(',')

    subject = 'New Customer Complaint - Universal Power Washing'
    body = f"""
A customer has submitted a complaint about a completed job.

Customer: {complaint.get('CustomerName', '')}
Email: {complaint.get('CustomerEmail', '')}
Phone: {complaint.get('CustomerPhone', '')}
Service: {complaint.get('Service', '')}
Address: {complaint.get('Address', '')}
Work request ID: {complaint.get('RequestID', '')}

Complaint:
{complaint.get('Description', '')}

Please log in to the admin dashboard to review this complaint.
"""

    return send_email(admin_emails, subject, body)


def send_request_status_email(work_request, status):
    """Notify a customer when their request is accepted or denied."""

    customer_email = work_request.get('Email', '')

    if status == 'Accepted':
        subject = 'Your Work Request Has Been Accepted!'
        message = (
            'Good news! Your work request has been accepted '
            'by Universal Power Washing.'
        )

    elif status == 'Denied':
        subject = 'Update Regarding Your Work Request'
        message = (
            'Unfortunately, we are unable to accept your work '
            'request at this time.'
        )

    else:
        return False

    price_line = ''
    if status == 'Accepted' and isinstance(work_request.get('PriceCents'), int):
        price_line = (
            f"Price: ${work_request['PriceCents'] / 100:,.2f}\n"
            "You can pay online or choose to pay in person under My requests.\n"
        )

    body = f"""
Hello {work_request.get('FirstName', 'Customer')},

{message}

Service: {work_request.get('Service', '')}
{price_line}
Thank you for choosing Universal Power Washing!

Universal Power Washing
"""

    return send_email(customer_email, subject, body)