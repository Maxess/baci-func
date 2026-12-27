# Upstream Galene (vendored)

This directory is a vendored copy of [Galene](https://github.com/jech/galene)
(the WebRTC videoconferencing server), so the school deployment can be
built with a single checkout:

- Upstream repository: https://github.com/jech/galene
- Site / docs: https://galene.org/
- Vendored commit: `5d3f7a3a92199b75829484fab0075c833c98c936`
- License: see `LICENCE` in this directory (unchanged, MIT).

## Local changes vs upstream

1. `static/index.html` — school-branded landing page (Persian, RTL).
   Direct visits to a group are bounced by the group's `authPortal`
   back into the portal's integrated classroom, so Galene's own UI is
   effectively unreachable for end users. All other upstream files
   are untouched.
2. Runtime directories `groups/` and `data/` are created by the deployment
   scripts / Docker volumes; portal-synced class groups appear as
   `groups/<class-slug>.json` (see `../portal/galene_sync.py`).

To update: replace this directory with a newer upstream checkout, re-apply
the `static/index.html` branding change, and keep `groups/`, `data/` and
`recordings/` from the old deployment.

3. The classroom UI that users actually see is NOT Galene's bundled page.
   The portal ships its own classroom client (`../portal/static/classroom.js`)
   which speaks Galene's wire protocol using a vendored copy of
   `static/protocol.js` (`../portal/static/galene-protocol.js`, MIT as
   upstream). Galene acts purely as the audio/video/chat transport.
   `static/school-branding.css` is generated at runtime by the portal
   from the admin branding settings (gitignored).
