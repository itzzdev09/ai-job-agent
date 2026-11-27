# Responsible use

## Account risk

LinkedIn, Naukri and most job boards restrict automated access in their terms. Using the browser stages can get your account limited or banned. This project paces itself but does **not** hide that it is automation, and offers no guarantee.

To lower the risk:

- Prefer the public ATS APIs.
- Keep `linkedin_auto_submit: false`.
- Keep batches small and the delays as they are.
- Stop if a site shows a CAPTCHA or warning.

## Email

- Cold email is regulated differently in each country (CAN-SPAM, GDPR, India's DPDP Act). Check what applies to you.
- Write only to addresses published for hiring. Stop when someone asks.
- Do not share or publish contact lists: they are other people's personal data.
- High volume from a personal account damages its reputation, including for replies you care about.

## Honesty

- Validation reduces the chance of invented resume content but does not remove it. Read every tailored resume before it goes out.
- Check every form answer in `config.yaml`. A wrong answer about experience, eligibility or certificates can cost the offer.
- Consent and protected-characteristic questions are yours to answer.

## Your credentials

Keep `.env`, `config/config.yaml`, `resumes/` and `chrome-automation-profile/` off GitHub. The profile folder contains live login sessions. The Chrome debug port lets any local program control that window, so close it when not in use.
