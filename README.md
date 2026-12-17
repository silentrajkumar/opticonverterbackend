# OptiConverter Backend

Python API for the PDF conversion tools used by OptiConverter.

## Features

- PDF compression with Ghostscript, retaining the original when compression would increase its size.
- PDF to JPG/PNG conversion, returning all pages in a ZIP archive.
- PDF to DOCX conversion with editable text, detected native tables, and OCR-positioned text on scanned pages.
- PDF to XLSX conversion with detected digital tables and OCR extraction for scanned pages.
- AVIF image conversion and resizing/cropping with fit or exact-dimension crop modes.
- PDF merge, page-range split, rotation, watermark, and metadata operations.
- AI mode for dropdown-selected conversion of supported image, PDF, Office, text, audio, video, and archive formats.
- Deterministic batch conversion of mixed PDF, DOCX, image, text, and Markdown uploads.

## Project structure

```text
src/
├── ai_converter.py                 # legacy import compatibility
├── app.py                          # legacy launch compatibility
├── convert_pdf_to_docx.py          # legacy import compatibility
└── opticonverterbackend/
    ├── app.py
    ├── ai_converter.py
    ├── convert_pdf_to_docx.py
    └── converters/
        ├── archive_converter.py
        ├── audio_converter.py
        ├── image_converter.py
        ├── office_converter.py
        ├── pdf_converter.py
        └── ...
```

`pyproject.toml` defines the installable package, test settings, and Ruff
configuration; `requirements.txt` supplies runtime dependencies. Root-level Python
files are reserved for project configuration and documentation. Legacy import
modules are kept under `src/` and included in the installed distribution.

## Converter modules

The installable application lives under `src/opticonverterbackend/`. Format-specific
conversion logic is separated under `src/opticonverterbackend/converters/`:

- `image_converter.py` handles raster image conversion.
- `pdf_converter.py` handles PDF rendering, compression, and editable DOCX export.
- `office_converter.py` handles Office and text documents.
- `audio_converter.py` and `video_converter.py` provide separate FFmpeg engines for each media type.
- `text_converter.py` lays out plain text and Markdown as PDF.
- `ocr_converter.py` handles OCR extraction from uploaded images.
- `archive_converter.py` handles ZIP and TAR archives.
- `router.py` validates the input/output pair and dispatches to the matching converter.
- `common.py` contains shared process helpers and conversion errors.

`opticonverterbackend.app` owns the HTTP routes. The top-level modules directly
under `src/` preserve older imports and launch commands; new application code
belongs in the `opticonverterbackend` package.

## Run locally

The recommended local setup uses Docker Compose so the API has all of its required conversion tools:

```sh
docker compose up --build -d
```

The API listens on port `8000` by default, matching the frontend's local Vite proxy. Stop it with `docker compose down`.

To run the API directly with Python, install Python 3.12+, Ghostscript, Poppler, Tesseract OCR, LibreOffice (Writer, Calc, and Impress), FFmpeg, and the HEIF system library first.

```sh
python -m venv .venv
```

Activate the virtual environment:

```powershell
.venv\Scripts\Activate.ps1
```

On macOS or Linux, use:

```sh
source .venv/bin/activate
```

Then install the package and run the API:

```sh
python -m pip install -e .
python -m opticonverterbackend
```

The API listens on port `8000` by default.

### Development and tests

Install the development tools and run the test suite and linter with:

```sh
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

### API

- `GET /health` returns `{ "status": "ok" }`.
- `GET /formats` returns supported conversion formats and is briefly cacheable. Conversion requests and file responses use `Cache-Control: no-store`.
- `POST /ai/chat` accepts a JSON `message`, optional `filename`, and optional `previous_format`. It interprets a request against supported conversion pairs and returns a conversion suggestion; it does not call an external AI provider or receive uploaded file contents.
- `POST /convert?format=<extension>` accepts one multipart `file` for standard single-file conversions.
- `POST /ai-convert?format=<extension>` accepts one multipart `file` for the supported conversion pairs offered through AI mode chat. Optional query parameters are `quality`, `compression`, and `compress=any`. Image resizing additionally accepts `resize=any`, `width`, `height`, and `resize_mode=fit|crop`. It supports AVIF, PDF-to-Excel (with OCR for scanned pages), image resize/crop, media compression, and other implemented pairs.
- `POST /api/ocr` accepts one multipart image `file` and returns recognized English text as JSON. Images are limited to 10 MB and 40 megapixels.
- `POST /api/import-file` accepts `{ "provider": "google-drive"|"dropbox", "url": "..." }` and returns a supported file from a public shared link. Private links are not supported; downloads are restricted to the selected provider's domains, limited to 50 MB, and rate limited to 20 requests per client per hour.
- `POST /api/analyze-password` accepts a multipart PDF, DOCX, PPTX, or XLSX `file` and returns whether open-password protection is present. It does not accept or return a password.
- `POST /api/remove-password` accepts a multipart `file` and its current `password`. It creates an unprotected copy of PDF, DOCX, PPTX, or XLSX files only; password guessing and removal of independent editing restrictions or rights management are not supported. Removing PDF encryption may remove restrictions attached to that encryption. Failed unlock attempts are limited to five per uploaded file per hour.
- `POST /api/feedback` accepts a JSON feedback message and emails it to the configured feedback address. It validates message fields and limits each client to five messages per hour.
- `POST /ai/convert?format=.jpg|.png|.docx|.pdf` accepts up to 10 mixed files in the
  `files` field and returns one ZIP containing the converted result for each file.
  `/convert/batch` is an alias for this endpoint. Supported inputs are PDF, DOCX,
  PNG/JPG, TXT, and Markdown. This mode is deterministic and does not call an
  external AI provider.
- `POST /pdf/merge` accepts multiple PDF fields named `files`.
- `POST /pdf/split` accepts `file`, `start`, and `end` form fields.
- `POST /pdf/rotate` accepts `file` and `degrees` form fields.
- `POST /pdf/watermark` accepts `file` and `text` form fields.
- `POST /pdf/metadata` accepts `file` and metadata form fields.

Uploads are limited to 50 MB, generated files to 100 MB, decoded images and OCR page renders to 40 megapixels, captured converter text output to 32 MB, and conversions to two minutes. Temporary files are removed after each request. Set `FRONTEND_ORIGIN` to a comma-separated list of exact browser origins for CORS.

### Feedback email delivery

Feedback is sent through Gmail SMTP. Configure `SMTP_USERNAME` and `SMTP_PASSWORD` on the API service; use a Google App Password for the `opticonverter@gmail.com` account. Set `FEEDBACK_FROM_EMAIL` to that account and `FEEDBACK_TO_EMAIL` to `opticonverter@gmail.com`. Never commit the SMTP password. The endpoint returns an error when SMTP is not configured, rather than reporting feedback as sent.

## Docker

The API listens on port `8000` by default. Start locally with `python -m opticonverterbackend`, or use
the included Docker Compose configuration. CORS is selected by the environment file:
local mode allows `http://localhost:5173`, while production mode allows
`https://opticonverter.com` and `https://www.opticonverter.com`.

For local development, create `.env.local` from `.env.example` and run:

```sh
docker compose --env-file .env.local up -d --build
curl http://127.0.0.1:8000/health
```

For production, create `.env.production` from `.env.production.example` and run:

```sh
docker compose --env-file .env.production up -d --build
```

### Automatic OCI deployment

Every push to `main` triggers `.github/workflows/deploy-oci.yml`. The workflow
runs the test suite and Ruff checks first. If they pass, it connects to the OCI
instance over SSH, updates `/opt/opticonverter` to the latest `main` commit,
rebuilds and restarts the Compose service, then checks
`http://127.0.0.1:8000/health`. Deployments are serialized so concurrent pushes
cannot update the production checkout at the same time.

The workflow defaults to the current instance at `129.225.109.39` with SSH user
`ubuntu`. To override these defaults, add repository variables under
**Settings → Secrets and variables → Actions**:

- `OCI_HOST`: the instance's public IP or SSH hostname.
- `OCI_USER`: the SSH login user.

Add these repository secrets in the same settings page:

- `OCI_SSH_PRIVATE_KEY`: the private key for the `ubuntu` account. Never commit
  this key or put it in a repository variable.

The workflow fetches the instance's ED25519 SSH host key and verifies its
fingerprint (`SHA256:rXkLOEq79nBZ2ErtZmeGjaDq5PlxdFNvqWWHWlEx9vw`) before
connecting. This prevents an unverified `ssh-keyscan` result from being trusted.
If you change `OCI_HOST` to a different instance, update the expected host
fingerprint in the workflow as well.

The VM must allow this SSH key to run `sudo -n` without an interactive password.
The deployment directory and production environment file must already exist at
`/opt/opticonverter` and `/opt/opticonverter/.env.production`. The workflow
leaves `.env.production` untouched and keeps the API bound to `127.0.0.1:8000`;
Nginx/HTTPS and OCI ingress must be configured separately before the public API
can be reached. Do not open port 8000 to the internet.

The frontend's deployment workflow sets `SITE_URL` to `https://opticonverter.com`;
the GitHub repository URL is not a browser origin. Set the frontend repository's
`CONVERTER_API_URL` Actions variable to the public HTTPS URL of this API. You can
override `FRONTEND_ORIGIN` in either environment file with a comma-separated list
of exact browser origins.

Put the API behind HTTPS and a reverse proxy before exposing it publicly, and
configure rate limiting for production use.
