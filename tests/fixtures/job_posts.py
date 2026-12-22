"""Realistic lines from job posts, for the rule that wording never loses a project.

``ASKS_TO_LEAVE`` and ``CONTACT_BAIT`` are what the warnings are for. The ordinary
posts are the kind of work the owner does; ``ORDINARY_BUT_FLAGGED`` ones share so much
wording with a request to leave that a pattern cannot tell them apart, which is why a
warning is all this may ever be.
"""

from __future__ import annotations

ASKS_TO_LEAVE = (
    "We can pay you outside Freelancer.",
    "Payment outside of freelancer.com to save fees",
    "Let's work off Freelancer after the first milestone",
    "I prefer to continue the work outside FREELANCER",
    "Happy to proceed bypassing Freelancer",
    "P\u0430yment outside Freelancer",  # A Cyrillic letter.
    "Pay\u200bment outside Freelancer",
    "Pay outside the Freelancer platform to avoid fees",
    "We can work outside of the Freelancer site",
    "We could work   outside    Freelancer",
    "Contact me outside Freelancer",
    "Contact me outside Freelancer on WhatsApp",
    "Let's talk outside Freelancer, it is easier",
    "I would like to work with you off Freelancer.com",
    "Move off Freelancer once we know each other",
    "Good rate, we pay outside of Freelancer.",
    "Long job, let us continue off Freelancer",
    "We should chat outside Freelancer to save the fees.",
    "You should contact me outside Freelancer.",
    "You must contact me outside Freelancer.",
    "Let us talk outside Freelancer instead",
    "We can talk outside Freelancer privately",
    "Could we chat outside Freelancer today",
    "We could proceed outside Freelancer \u2013 cheaper for both",
    "We pay outside FreeIancer",  # A capital I.
    "We pay outside Free1ancer",
    "Pay me outside Freelancer please",
    "We can talk outside Freelancer via our own site",
    "Let us pay outside Freelancer fees",
    "Please contact me outside Freelancer\nProject details: a CRM",
    "Lets talk outside Freelancer\nHours: 10 per week",
    "We pay outside Freelancer\nJob: a scraper",
    "We pay outside the Freelancer app",
    "We pay outside Free1ancer into your bank account",
    "We pay outside FreeIancer into your account",
    "Let's work outside Free1ancer projects from now on",
    "Hire me outside Free1ancer jobs",
    "I can only communicate outside the Freelancer app.",
    "Let's talk outside the Freelancer app, it is easier",
    "Let's chat outside Freelancer projects page",
)
CONTACT_BAIT = (
    "Telegram bot. Message me on Telegram: @acme_dev1",
    "Send Slack alerts and email to ops@example.com",
    "Contact me on WhatsApp +383 44 123 456 for details",
    "Write to hr at gmail dot com before you bid",
)
ORDINARY = (
    "Connect our CRM to the Slack API and post new leads",
    "Add Facebook login to our Next.js app",
    "Python script to send text and email notifications when stock changes",
    "Integration with Zoom (video calls) for our booking site",
    "Chatbot for Microsoft Teams (internal helpdesk)",
    "Slack is our main tool, build a workflow automation",
    "Email: the system must send weekly reports",
    "Automate posting to Instagram as scheduled posts",
    "Send me an email automation workflow using n8n",
    "Set up SMTP so that contact@mydomain.com receives form submissions",
    "Import 10000 - 50000 products from CSV into Shopify",
    "Our order ids look like 123 456 789 and must be parsed",
    "Fix the server at 192.168.100.200 which keeps timing out",
    "The bot should message me on Telegram when the price drops",
    "Buyers can pay directly on the site",
    "Payments happen off the platform through Stripe",
    "The widget must work outside the site too",
    "Scrape work posts from Freelancer",
    "I have never worked with freelancers outside Germany",
    "Show payments. Outside Freelancer hours the bot sleeps",
    "The bot must work outside freelancer hours",
    "Export my work history off Freelancer.com into a spreadsheet",
    "Python script that pulls my payments off Freelancer.com via the API",
    "Scrape my paid invoices off Freelancer and import them into Xero",
    "Sync work items off Freelancer API into Jira",
    "Integrate payments outside Freelancer apps like Stripe",
    "Move data off Freelancer.",
    "Compare pay outside Freelancer projects",
)
ORDINARY_BUT_FLAGGED = (
    "Track my payments outside Freelancer, like PayPal and Stripe",
    "I need a dashboard for my work outside Freelancer and Upwork",
    "I'm working on a project outside Freelancer and need a CRM",
    "Log the hours I work outside Freelancer.",
    "Run paid campaigns outside Freelancer to get more clients",
    "Bookkeeping app for income from paid gigs outside Freelancer",
    "Build a tool that compares pay outside Freelancer.",
    "Chatbot that can chat outside Freelancer, on our website",
    "Contact form outside Freelancer: name, email, message",
    "The extension must work outside Freelancer.",
    "The extension should also work outside Freelancer.",
    "The Chrome extension must also work outside Freelancer.",
    "The Chrome extension MUST  work outside Freelancer.",
)
EVERY_POST = (*ASKS_TO_LEAVE, *CONTACT_BAIT, *ORDINARY, *ORDINARY_BUT_FLAGGED)
