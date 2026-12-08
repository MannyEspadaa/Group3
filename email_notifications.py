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

def send_new_complaint_email(complaint):
    """Notify administrators when a customer submits a job complaint."""

    admin_emails = os.environ.get(
        'ADMIN_NOTIFICATION_EMAILS', ''
    ).split(',')

    subject = 'New Customer Complaint - Universal Power Washing'

    body = f"""
A customer has submitted a complaint regarding a completed job.

Customer: {complaint.get('CustomerName', '')}

Email: {complaint.get('CustomerEmail', '')}

Phone: {complaint.get('CustomerPhone', '')}

Service: {complaint.get('Service', '')}

Address: {complaint.get('Address', '')}

Work Request ID: {complaint.get('RequestID', '')}

Complaint Description:
{complaint.get('Description', '')}

Complaint Status: {complaint.get('Status', 'Open')}

Please log in to the admin dashboard to review and resolve this complaint.
"""

    return send_email(admin_emails, subject, body)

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
            "Payment will be available after the work is completed.\n"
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


def send_payment_receipt_email(work_request, receipt_id):
    """Email a customer after the job is complete and payment is confirmed."""

    customer_email = work_request.get('Email', '')
    amount_cents = work_request.get(
        'AmountPaidCents', work_request.get('PriceCents', 0)
    )
    amount = amount_cents / 100 if isinstance(amount_cents, int) else 0

    paid_at = work_request.get('PaidAt')
    completed_at = work_request.get('CompletedAt')

    def date_text(value):
        if hasattr(value, 'strftime'):
            return value.strftime('%B %d, %Y')
        return str(value or 'Not available')

    address = ', '.join(
        part for part in [
            work_request.get('Address', ''),
            work_request.get('City', ''),
            work_request.get('State', ''),
            work_request.get('ZipCode', '')
        ] if part
    )

    subject = 'Payment Receipt - Universal Power Washing'
    body = f"""
Hello {work_request.get('FirstName', 'Customer')},

Thank you for choosing Universal Power Washing. Your job has been completed and your payment has been received.

PAYMENT RECEIPT
Receipt ID: {receipt_id}
Service: {work_request.get('Service', 'Work service')}
Address: {address or 'Not provided'}
Date completed: {date_text(completed_at)}
Date paid: {date_text(paid_at)}
Payment method: {work_request.get('PaymentMethod', 'Not available')}
Amount paid: ${amount:,.2f}
Payment status: PAID

Thank you for your business!

Universal Power Washing
"""

    return send_email(customer_email, subject, body)
