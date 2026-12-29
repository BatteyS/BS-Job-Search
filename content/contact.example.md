---
name: Your Name
phone: (555) 555-5555
email: you@example.com
location: City, ST
linkedin:
github:
website:
portfolio:
---

Copy this file to `content/contact.local.md` and fill in your real details.

`name` and `email` are required. The rest are optional: leave one blank and it is left
off the resume. Links print after your location, without the `https://` — write them
as `linkedin.com/in/you` or `https://you.example.com`. Write everything as plain text;
the builder escapes it.

`contact.local.md` is gitignored on purpose — it is the only file holding personal
contact information, so your phone number and email stay out of the repository. Keep the
repository private all the same: your profile and resume facts are tracked in it.

**Do this once on each new machine, and save the API keys again there too.** Since this file never
syncs, `build_resume.py` will stop with an explicit message if it is missing rather than
quietly emitting a resume with placeholder contact details.
