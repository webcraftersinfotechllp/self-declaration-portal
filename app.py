import os
import io
import re
import json
import uuid
import smtplib
import tempfile
import threading
import subprocess
import unicodedata
from pathlib import Path
from shutil import which
from email.message import EmailMessage
from functools import wraps

from flask import (
    Flask, render_template, redirect, url_for,
    request, flash, abort, jsonify, send_file
)
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from werkzeug.utils import secure_filename
from sqlalchemy import func, or_
from dotenv import load_dotenv
from docxtpl import DocxTemplate, InlineImage
from jinja2 import TemplateSyntaxError
from docx.shared import Mm
from docx import Document
from PIL import Image, ImageDraw, ImageOps

from models import db, User, State, Department, FormTemplate

load_dotenv()

CONTACT_EMAIL_RE = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)
PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
DOTTED_LINE = "............................"
PHOTO_PLACEHOLDER_MARKER = "[ Photo / Sign ]"
SALUTATIONS = ('श्री', 'श्रीमती', 'कुमारी')
PDF_CONVERSION_SEMAPHORE = threading.Semaphore(2)


def is_optional_field_name(field_name):
    lower_name = (field_name or '').lower()
    return lower_name.startswith('opt_') or lower_name.endswith('_optional')


def clean_optional_field_label(field_name, label):
    clean_label = (label or field_name or '').strip()
    if is_optional_field_name(field_name):
        if clean_label.lower().startswith('opt_'):
            clean_label = clean_label[4:].strip()
        if clean_label.lower().endswith('_optional'):
            clean_label = clean_label[:-9].strip()
    return clean_label or field_name


def normalize_field_metadata(field, idx=0):
    normalized = dict(field)
    key = str(normalized.get('key') or f'field_{idx}').strip()
    normalized['key'] = key
    normalized['required'] = not is_optional_field_name(key)
    normalized['label'] = clean_optional_field_label(
        key,
        normalized.get('label') or normalized.get('field_label') or key,
    )
    return normalized

PDF_LOADING_SNIPPET = r"""
<div id="pdf-loading-overlay" style="display:none;position:fixed;inset:0;background:rgba(15,23,42,0.55);z-index:99999;align-items:center;justify-content:center;">
  <div style="background:#ffffff;color:#0f172a;padding:24px 30px;border-radius:14px;box-shadow:0 14px 36px rgba(0,0,0,0.25);width:min(90vw,360px);font-family:system-ui,-apple-system,sans-serif;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
      <div style="display:flex;align-items:center;gap:10px;font-size:15px;font-weight:700;">
        <span style="width:18px;height:18px;border:3px solid #cbd5e1;border-top-color:#0f172a;border-radius:50%;display:inline-block;animation:pdfSpin 0.8s linear infinite;"></span>
        <span id="pdf-loading-stage">Preparing PDF...</span>
      </div>
      <span id="pdf-loading-percent" style="font-size:14px;font-weight:700;color:#0f172a;">0%</span>
    </div>
    <div style="width:100%;height:8px;background:#e2e8f0;border-radius:999px;overflow:hidden;">
      <div id="pdf-loading-bar" style="width:0%;height:100%;background:#0f172a;border-radius:999px;transition:width 0.25s ease;"></div>
    </div>
  </div>
</div>
<style>@keyframes pdfSpin { to { transform: rotate(360deg); } }</style>
<script>
(function() {
  const overlay = document.getElementById('pdf-loading-overlay');
  const bar = document.getElementById('pdf-loading-bar');
  const pctEl = document.getElementById('pdf-loading-percent');
  const stageEl = document.getElementById('pdf-loading-stage');
  if (!overlay || !bar || !pctEl || !stageEl) return;

  let progressTimer = null;
  let hideTimer = null;
  let active = false;
  let filledPdfPending = false;

  function setProgress(val) {
    const clamped = Math.max(0, Math.min(100, Math.round(val)));
    bar.style.width = clamped + '%';
    pctEl.textContent = clamped + '%';
    if (clamped < 25) {
      stageEl.textContent = 'Preparing fields...';
    } else if (clamped < 65) {
      stageEl.textContent = 'Rendering document...';
    } else if (clamped < 99) {
      stageEl.textContent = 'Generating PDF...';
    } else {
      stageEl.textContent = 'Downloading PDF...';
    }
  }

  function hideLoaderNow() {
    if (!active) return;
    active = false;
    clearInterval(progressTimer);
    clearTimeout(hideTimer);
    setProgress(100);
    setTimeout(function() {
      overlay.style.display = 'none';
      setProgress(0);
    }, 150);
  }

  function showLoader() {
    clearInterval(progressTimer);
    clearTimeout(hideTimer);
    active = true;

    let current = 8;
    setProgress(current);
    overlay.style.display = 'flex';

    progressTimer = setInterval(function() {
      if (!active) return;
      if (current < 94) {
        const step = current < 45 ? 7 : (current < 78 ? 4 : 2);
        current = Math.min(94, current + step);
        setProgress(current);
      }
    }, 250);

    hideTimer = setTimeout(function() {
      hideLoaderNow();
    }, 15000);
  }

  function getDownloadFilename(response) {
    const disposition = response.headers.get('Content-Disposition') || '';
    const encodedMatch = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    if (encodedMatch) {
      try {
        return decodeURIComponent(encodedMatch[1].trim().replace(/^"|"$/g, ''));
      } catch (error) {
        console.error('Could not decode the PDF filename.', error);
      }
    }

    const filenameMatch = disposition.match(/filename="?([^";]+)"?/i);
    return filenameMatch ? filenameMatch[1].trim() : 'filled.pdf';
  }

  async function submitFilledPdf(form) {
    try {
      const response = await fetch(form.action, {
        method: (form.method || 'POST').toUpperCase(),
        body: new FormData(form),
        credentials: 'same-origin'
      });
      const contentType = response.headers.get('Content-Type') || '';

      if (response.ok && contentType.toLowerCase().includes('application/pdf')) {
        const pdfBlob = await response.blob();
        const downloadUrl = URL.createObjectURL(pdfBlob);
        const downloadLink = document.createElement('a');
        downloadLink.href = downloadUrl;
        downloadLink.download = getDownloadFilename(response);
        document.body.appendChild(downloadLink);
        downloadLink.click();
        downloadLink.remove();
        setTimeout(function() {
          URL.revokeObjectURL(downloadUrl);
        }, 1000);
        filledPdfPending = false;
        hideLoaderNow();
        return;
      }

      if (contentType.toLowerCase().includes('text/html')) {
        const responseHtml = await response.text();
        filledPdfPending = false;
        hideLoaderNow();
        document.open();
        document.write(responseHtml);
        document.close();
      } else {
        filledPdfPending = false;
        hideLoaderNow();
        window.alert('Could not generate the PDF. Please try again.');
      }
    } catch (error) {
      filledPdfPending = false;
      hideLoaderNow();
      console.error('Failed to download the filled PDF.', error);
      window.alert('Could not download the PDF. Please try again.');
    }
  }

  function isFilledPdfUrl(u) {
    return (u || '').includes('/generate') || (u || '').includes('/pdf');
  }

  document.querySelectorAll('form').forEach(function(form) {
    const action = form.getAttribute('action') || '';
    if (action.includes('/generate')) {
      form.addEventListener('submit', function(event) {
        event.preventDefault();
        if (filledPdfPending) return;
        filledPdfPending = true;
        showLoader();
        clearTimeout(hideTimer);
        submitFilledPdf(form);
      });
    } else if (isFilledPdfUrl(action)) {
      form.addEventListener('submit', showLoader);
    }
  });

  document.querySelectorAll('a[href]').forEach(function(link) {
    const href = link.getAttribute('href') || '';
    if (isFilledPdfUrl(href)) {
      link.addEventListener('click', showLoader);
    }
  });

  window.addEventListener('blur', function() {
    if (active && !filledPdfPending) {
      setTimeout(hideLoaderNow, 400);
    }
  });

  document.addEventListener('visibilitychange', function() {
    if (document.hidden && active && !filledPdfPending) {
      hideLoaderNow();
    }
  });
})();
</script>
</body>
"""


app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'swayamghoshna-secret-key-change-in-prod')
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///../instance/swayamghoshna.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOCX_UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads', 'docx_templates')
BLANK_PDF_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads', 'blank_pdfs')
TEMP_MEDIA_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads', 'temp_media')
os.makedirs(DOCX_UPLOAD_FOLDER, exist_ok=True)
os.makedirs(BLANK_PDF_FOLDER, exist_ok=True)
os.makedirs(TEMP_MEDIA_FOLDER, exist_ok=True)

app.config['DOCX_UPLOAD_FOLDER'] = DOCX_UPLOAD_FOLDER
app.config['BLANK_PDF_FOLDER'] = BLANK_PDF_FOLDER
app.config['TEMP_MEDIA_FOLDER'] = TEMP_MEDIA_FOLDER

db.init_app(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'


def resolve_uploaded_file(subfolder_name, filename):
    if not filename:
        return None
    candidates = [
        os.path.join(BASE_DIR, 'static', 'uploads', subfolder_name, filename),
        os.path.join(BASE_DIR, '..', r'static \ uploads', subfolder_name, filename),
        os.path.join(BASE_DIR, '..', 'static', 'uploads', subfolder_name, filename),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


@app.after_request
def inject_pdf_loading_overlay(response):
    if (
        response.content_type
        and 'text/html' in response.content_type
        and not response.direct_passthrough
    ):
        html = response.get_data(as_text=True)
        if '</body>' in html and 'id="pdf-loading-overlay"' not in html:
            response.set_data(html.replace('</body>', PDF_LOADING_SNIPPET, 1))
    return response


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def super_admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != 'super_admin':
            abort(403)
        return f(*args, **kwargs)
    return decorated_function


def seed_initial_data():
    if not User.query.filter_by(role='super_admin').first():
        super_admin = User(
            name='Super Admin',
            email='admin@swayamghoshna.in',
            role='super_admin',
            is_active_user=True
        )
        super_admin.set_password('Admin@123')
        db.session.add(super_admin)

    if not State.query.filter_by(code='MH').first():
        mh = State(name='Maharashtra', code='MH')
        db.session.add(mh)
        db.session.flush()

        default_depts = ['Revenue', 'Agriculture', 'Social Justice', 'Education', 'Rural Development']
        for d_name in default_depts:
            db.session.add(Department(name=d_name, state_id=mh.id))

    db.session.commit()


def get_soffice_executable():
    candidates = [
        os.getenv('LIBREOFFICE_BIN', '').strip(),
        'soffice',
        r'C:\Program Files\LibreOffice\program\soffice.exe',
        r'C:\Program Files (x86)\LibreOffice\program\soffice.exe',
    ]
    for path in candidates:
        if not path:
            continue
        if os.path.isfile(path):
            return path
        found = which(path)
        if found:
            return found
    raise FileNotFoundError('LibreOffice (soffice) executable not found.')


def extract_docx_fields(docx_path):
    doc = Document(docx_path)
    seen = set()
    fields = []

    def scan_text(text):
        for key in PLACEHOLDER_RE.findall(text or ''):
            if key not in seen:
                seen.add(key)
                lower_key = key.lower()
                if 'date' in lower_key:
                    ftype = 'date'
                elif any(w in lower_key for w in ('photo', 'signature', 'sign', 'image')):
                    ftype = 'image'
                elif any(w in lower_key for w in ('address', 'reason', 'details', 'remark')):
                    ftype = 'textarea'
                else:
                    ftype = 'text'

                fields.append({
                    'key': key,
                    'label': clean_optional_field_label(key, key),
                    'type': ftype,
                    'order': len(fields) + 1,
                    'required': not is_optional_field_name(key),
                })

    for p in doc.paragraphs:
        scan_text(p.text)

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    scan_text(p.text)

    return fields


def get_salutation_placeholders(docx_path):
    return {
        field['key']
        for field in extract_docx_fields(docx_path)
        if field['key'] in ('salutation', 'salutation_optional')
    }


def get_sorted_fields(form):
    try:
        items = json.loads(form.fields_json or '[]')
    except Exception:
        return []
    if not isinstance(items, list):
        return []
    normalized_fields = [
        normalize_field_metadata(f, idx)
        for idx, f in enumerate(items)
        if isinstance(f, dict)
    ]
    return sorted(
        normalized_fields,
        key=lambda f: int(f.get('order', 999))
    )


def build_blank_context(fields):
    context = {}
    for idx, field in enumerate(fields):
        key = (field.get('key') or f'field_{idx}').strip()
        if not key:
            continue
        optional = is_optional_field_name(key)
        ftype = (field.get('type') or field.get('field_type') or 'text').strip().lower()
        if ftype in ('image', 'photo', 'signature'):
            context[key] = PHOTO_PLACEHOLDER_MARKER
        elif optional:
            context[key] = ''
        elif ftype == 'textarea':
            context[key] = f'{DOTTED_LINE}\n{DOTTED_LINE}'
        else:
            context[key] = DOTTED_LINE
    return context


def build_photo_placeholder_inline_image(tpl, tmpdir, field_key=''):
    is_signature = any(w in (field_key or '').lower() for w in ('sign', 'signature'))
    box_w_px, box_h_px = (350, 140) if is_signature else (250, 350)
    box_w_mm, box_h_mm = (35.0, 14.0) if is_signature else (25.0, 35.0)

    canvas = Image.new('RGB', (box_w_px, box_h_px), 'white')
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, box_w_px - 1, box_h_px - 1), outline='#555555', width=2)
    placeholder_text = 'Signature' if is_signature else 'Photo'
    from PIL import ImageFont
    try:
        font = ImageFont.truetype(
            r'C:\Windows\Fonts\arial.ttf',
            size=28 if is_signature else 36
        )
    except Exception:
        font = ImageFont.load_default(size=36)
    bbox = draw.textbbox((0, 0), placeholder_text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(
        ((box_w_px - text_w) // 2, (box_h_px - text_h) // 2 - bbox[1]),
        placeholder_text,
        fill='#555555',
        font=font
    )

    placeholder_path = os.path.join(
        tmpdir,
        f'placeholder_{("signature" if is_signature else "photo")}_{uuid.uuid4().hex}.png'
    )
    canvas.save(placeholder_path, format='PNG')
    return InlineImage(tpl, placeholder_path, width=Mm(box_w_mm), height=Mm(box_h_mm))


def build_passport_inline_image(tpl, img_path, tmpdir, field_key=''):
    is_signature = any(w in (field_key or '').lower() for w in ('sign', 'signature'))
    if is_signature:
        sig_w_mm = 35.0
        sig_h_mm = 14.0
        sig_w_px = 350
        sig_h_px = 140
        try:
            with Image.open(img_path) as im:
                im = ImageOps.exif_transpose(im).convert('RGB')
                im.thumbnail((sig_w_px - 8, sig_h_px - 8), Image.Resampling.LANCZOS)
                canvas = Image.new('RGB', (sig_w_px, sig_h_px), 'white')
                canvas.paste(im, ((sig_w_px - im.width) // 2, (sig_h_px - im.height) // 2))
                ImageDraw.Draw(canvas).rectangle(
                    (0, 0, sig_w_px - 1, sig_h_px - 1),
                    outline='#555555',
                    width=2
                )
                out_path = os.path.join(tmpdir, f'sig_{uuid.uuid4().hex}.png')
                canvas.save(out_path, format='PNG')
                return InlineImage(tpl, out_path, width=Mm(sig_w_mm), height=Mm(sig_h_mm))
        except Exception:
            return build_photo_placeholder_inline_image(tpl, tmpdir, field_key)

    passport_w_mm = 25.0
    passport_h_mm = 35.0
    passport_w_px = 250
    passport_h_px = 350

    try:
        with Image.open(img_path) as im:
            im = ImageOps.exif_transpose(im).convert('RGB')
            im.thumbnail((passport_w_px - 8, passport_h_px - 8), Image.Resampling.LANCZOS)
            canvas = Image.new('RGB', (passport_w_px, passport_h_px), 'white')
            canvas.paste(im, ((passport_w_px - im.width) // 2, (passport_h_px - im.height) // 2))
            ImageDraw.Draw(canvas).rectangle(
                (0, 0, passport_w_px - 1, passport_h_px - 1),
                outline='#555555',
                width=2
            )
            fitted_path = os.path.join(tmpdir, f'passport_{uuid.uuid4().hex}.png')
            canvas.save(fitted_path, format='PNG')
            return InlineImage(tpl, fitted_path, width=Mm(passport_w_mm), height=Mm(passport_h_mm))
    except Exception:
        return build_photo_placeholder_inline_image(tpl, tmpdir, field_key)


def _convert_docx_via_unoserver(filled_docx_path, generated_pdf_path):
    unoconvert_bin = which('unoconvert') or 'unoconvert'
    host = os.getenv('UNOSERVER_HOST', '127.0.0.1').strip() or '127.0.0.1'
    port = os.getenv('UNOSERVER_PORT', '2003').strip() or '2003'
    subprocess.run(
        [
            unoconvert_bin,
            '--convert-to',
            'pdf',
            '--host',
            host,
            '--port',
            port,
            filled_docx_path,
            generated_pdf_path,
        ],
        check=True,
        timeout=20,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def render_docx_to_pdf_bytes(docx_template_path, context_data=None, context_builder=None):
    soffice_bin = get_soffice_executable()
    use_unoserver = os.getenv('USE_UNOSERVER', '0').strip().lower() in {'1', 'true', 'yes', 'on'}

    with PDF_CONVERSION_SEMAPHORE:
        with tempfile.TemporaryDirectory() as tmpdir:
            filled_docx_path = os.path.join(tmpdir, 'filled.docx')
            generated_pdf_path = os.path.join(tmpdir, 'filled.pdf')

            tpl = DocxTemplate(docx_template_path)

            final_context = dict(context_data or {})
            if callable(context_builder):
                built = context_builder(tpl, tmpdir)
                if isinstance(built, dict):
                    final_context.update(built)

            for key, value in list(final_context.items()):
                if value == PHOTO_PLACEHOLDER_MARKER or (
                    key and any(photo_name in str(key).lower() for photo_name in ('photo', 'photograph', 'signature', 'image'))
                    and value == ''
                ):
                    field_key = str(key)
                    final_context[key] = build_photo_placeholder_inline_image(tpl, tmpdir, field_key)

            for photo_key in ('photo', 'photo_optional', 'photo_placeholder', 'photograph', 'signature', 'image'):
                if photo_key not in final_context:
                    final_context[photo_key] = build_photo_placeholder_inline_image(
                        tpl,
                        tmpdir,
                        field_key=photo_key
                    )

            try:
                tpl.render(final_context)
            except TemplateSyntaxError as exc:
                app.logger.exception(
                    'DOCX rendering failed: path=%s token=%r line=%s',
                    docx_template_path,
                    exc.message,
                    exc.lineno,
                )
                raise
            tpl.save(filled_docx_path)

            converted = False
            if use_unoserver:
                try:
                    _convert_docx_via_unoserver(filled_docx_path, generated_pdf_path)
                    converted = os.path.isfile(generated_pdf_path)
                except Exception:
                    converted = False

            if not converted:
                profile_dir = Path(os.path.join(tmpdir, 'lo_profile'))
                profile_dir.mkdir(parents=True, exist_ok=True)

                subprocess.run(
                    [
                        soffice_bin,
                        f'-env:UserInstallation={profile_dir.as_uri()}',
                        '--headless',
                        '--norestore',
                        '--nofirststartwizard',
                        '--convert-to',
                        'pdf',
                        '--outdir',
                        tmpdir,
                        filled_docx_path,
                    ],
                    check=True,
                    timeout=30,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

            if not os.path.isfile(generated_pdf_path):
                raise RuntimeError('LibreOffice did not produce output PDF.')

            with open(generated_pdf_path, 'rb') as f:
                return f.read()


@app.route('/')
def index():
    state_id = request.args.get('state_id', type=int)
    dept_id = request.args.get('dept_id', type=int)
    language = request.args.get('language', '').strip()
    q = request.args.get('q', '').strip()

    query = FormTemplate.query.filter_by(status='verified')

    if state_id:
        query = query.filter_by(state_id=state_id)
    if dept_id:
        query = query.filter_by(department_id=dept_id)
    if language:
        query = query.filter_by(language=language)
    if q:
        query = query.outerjoin(State).outerjoin(Department).filter(
            or_(
                FormTemplate.title.ilike(f'%{q}%'),
                FormTemplate.context_info.ilike(f'%{q}%'),
                State.name.ilike(f'%{q}%'),
                Department.name.ilike(f'%{q}%')
            )
        )

    forms = query.order_by(FormTemplate.created_at.desc()).all()
    states = State.query.order_by(State.name.asc()).all()
    departments = (
        Department.query.filter_by(state_id=state_id).order_by(Department.name.asc()).all()
        if state_id else
        Department.query.order_by(Department.name.asc()).all()
    )
    languages = [
        lang
        for (lang,) in (
            db.session.query(FormTemplate.language)
            .filter(
                FormTemplate.status == 'verified',
                FormTemplate.language.isnot(None),
                func.trim(FormTemplate.language) != ''
            )
            .distinct()
            .order_by(FormTemplate.language.asc())
            .all()
        )
    ]
    states_with_counts = (
        db.session.query(State, func.count(FormTemplate.id))
        .outerjoin(
            FormTemplate,
            (FormTemplate.state_id == State.id) & (FormTemplate.status == 'verified')
        )
        .group_by(State.id)
        .order_by(State.name.asc())
        .all()
    )
    departments_with_counts = (
        db.session.query(Department, func.count(FormTemplate.id))
        .outerjoin(
            FormTemplate,
            (FormTemplate.department_id == Department.id) & (FormTemplate.status == 'verified')
        )
        .group_by(Department.id)
        .order_by(Department.name.asc())
        .all()
    )
    total_verified_count = FormTemplate.query.filter_by(status='verified').count()

    return render_template(
        'public/index.html',
        forms=forms,
        states=states,
        departments=departments,
        languages=languages,
        states_with_counts=states_with_counts,
        departments_with_counts=departments_with_counts,
        total_verified_count=total_verified_count,
        selected_state=state_id,
        selected_dept=dept_id,
        selected_lang=language,
        selected_language=language,
        q=q,
        search_q=q
    )


@app.route('/admin/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('admin_dashboard'))

    if request.method == 'POST':
        selected_role = request.form.get('role', 'admin')
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        user = User.query.filter_by(email=email, role=selected_role).first()
        if user and user.check_password(password):
            if not user.is_active_user:
                flash('Your account has been deactivated. Please contact the Super Admin.', 'danger')
                return redirect(url_for('login'))
            login_user(user)
            return redirect(url_for('admin_dashboard'))

        flash('Invalid role, email, or password.', 'danger')

    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))


@app.route('/about')
def about():
    total_forms = FormTemplate.query.filter_by(status='verified').count()
    total_states = State.query.count()
    return render_template(
        'public/about.html',
        total_forms=total_forms,
        total_states=total_states
    )


@app.route('/contact', methods=['GET', 'POST'])
def contact():
    submitted = request.args.get('submitted') == '1'
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        subject = request.form.get('subject', '').strip()
        message = request.form.get('message', '').strip()
        valid_name = (
            1 <= len(name) <= 80
            and any(char.isalpha() for char in name)
            and all(
                char.isalpha()
                or unicodedata.category(char).startswith('M')
                or char in " .'-"
                for char in name
            )
        )
        valid_email = (
            len(email) <= 254
            and CONTACT_EMAIL_RE.fullmatch(email) is not None
        )
        valid_subject = (
            1 <= len(subject) <= 120
            and '\r' not in subject
            and '\n' not in subject
        )
        valid_message = 1 <= len(message) <= 5000

        if not (valid_name and valid_email and valid_subject and valid_message):
            flash('Please provide a valid name, email, topic, and message.', 'danger')
            return redirect(url_for('contact'))

        try:
            mail_server = os.environ['MAIL_SERVER']
            mail_port = int(os.environ['MAIL_PORT'])
            mail_username = os.environ['MAIL_USERNAME']
            mail_password = os.environ['MAIL_PASSWORD']
            use_tls = os.getenv('MAIL_USE_TLS', '').strip().lower() in {
                'true', '1', 'yes', 'on'
            }
            if not all((mail_server, mail_username, mail_password)):
                raise ValueError('SMTP configuration is incomplete.')

            email_message = EmailMessage()
            email_message['From'] = mail_username
            email_message['To'] = mail_username
            email_message['Subject'] = f'Contact form: {subject}'
            email_message['Reply-To'] = email
            email_message.set_content(
                f'Name: {name}\n'
                f'Email: {email}\n'
                f'Topic: {subject}\n\n'
                f'Message:\n{message}'
            )

            with smtplib.SMTP(mail_server, mail_port, timeout=15) as smtp:
                if use_tls:
                    smtp.starttls()
                smtp.login(mail_username, mail_password)
                smtp.send_message(email_message)
        except Exception:
            app.logger.exception('Failed to send contact form email.')
            flash('We could not send your message. Please try again later.', 'danger')
            return redirect(url_for('contact'))

        return redirect(url_for('contact', submitted='1'))

    return render_template('public/contact.html', submitted=submitted)


@app.route('/privacy-policy')
def privacy_policy():
    return render_template('public/legal.html', page='privacy')


@app.route('/terms-and-conditions')
def terms_conditions():
    return render_template('public/legal.html', page='terms')


@app.route('/disclaimer')
def disclaimer():
    return render_template('public/legal.html', page='disclaimer')


@app.route('/cookie-policy')
def cookie_policy():
    return render_template('public/legal.html', page='cookies')


@app.route('/schemes')
def all_schemes():
    return render_template('public/schemes.html')


@app.route('/admin/dashboard')
@login_required
def admin_dashboard():
    forms = FormTemplate.query.order_by(FormTemplate.created_at.desc()).all()
    return render_template('admin/dashboard.html', forms=forms)


@app.route('/admin/forms/<int:form_id>/edit', methods=['GET', 'POST'])
@login_required
def admin_edit_form(form_id):
    form = FormTemplate.query.get_or_404(form_id)

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        state_id = request.form.get('state_id', type=int)
        department_id = request.form.get('department_id', type=int)
        language = request.form.get('language', '').strip()
        state = db.session.get(State, state_id) if state_id else None
        department = db.session.get(Department, department_id) if department_id else None

        if not title or not state or not department or department.state_id != state.id or not language:
            flash('Please provide a valid title, state, department, and language.', 'danger')
            return redirect(url_for('admin_edit_form', form_id=form.id))

        docx_file = request.files.get('docx_template')
        blank_pdf_file = request.files.get('blank_pdf')
        has_new_docx = bool(docx_file and docx_file.filename)
        has_new_blank_pdf = bool(blank_pdf_file and blank_pdf_file.filename)

        if has_new_docx and not docx_file.filename.lower().endswith('.docx'):
            flash('Please upload a valid .docx template file.', 'danger')
            return redirect(url_for('admin_edit_form', form_id=form.id))
        if has_new_blank_pdf and not blank_pdf_file.filename.lower().endswith('.pdf'):
            flash('Please upload a valid .pdf file.', 'danger')
            return redirect(url_for('admin_edit_form', form_id=form.id))

        if title != form.title:
            base_slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-') or 'form'
            slug = base_slug
            counter = 1
            while FormTemplate.query.filter(
                FormTemplate.slug == slug,
                FormTemplate.id != form.id,
            ).first():
                slug = f'{base_slug}-{counter}'
                counter += 1
        else:
            slug = form.slug

        new_docx_filename = None
        new_blank_pdf_filename = None
        new_file_paths = []
        refreshed_fields = None

        if has_new_docx:
            docx_safe_name = secure_filename(docx_file.filename) or 'template.docx'
            new_docx_filename = f'{uuid.uuid4().hex}_{docx_safe_name}'
            new_docx_path = os.path.join(app.config['DOCX_UPLOAD_FOLDER'], new_docx_filename)
            docx_file.save(new_docx_path)
            new_file_paths.append(new_docx_path)
            try:
                detected_fields = extract_docx_fields(new_docx_path)
            except Exception:
                os.remove(new_docx_path)
                app.logger.exception('Failed to validate uploaded DOCX path=%s', new_docx_path)
                flash('The uploaded DOCX template could not be opened.', 'danger')
                return redirect(url_for('admin_edit_form', form_id=form.id))

            existing_fields = {
                field['key']: field
                for field in get_sorted_fields(form)
            }
            detected_keys = {field['key'] for field in detected_fields}
            next_order = max(
                (
                    int(field.get('order', 0))
                    for key, field in existing_fields.items()
                    if key in detected_keys
                ),
                default=0,
            ) + 1
            refreshed_fields = []
            for detected_field in detected_fields:
                existing_field = existing_fields.get(detected_field['key'])
                if existing_field:
                    for setting in ('label', 'type', 'order'):
                        if setting in existing_field:
                            detected_field[setting] = existing_field[setting]
                else:
                    detected_field['order'] = next_order
                    next_order += 1
                refreshed_fields.append(detected_field)

        if has_new_blank_pdf:
            pdf_safe_name = secure_filename(blank_pdf_file.filename) or 'blank.pdf'
            new_blank_pdf_filename = f'{uuid.uuid4().hex}_{pdf_safe_name}'
            new_blank_pdf_path = os.path.join(
                app.config['BLANK_PDF_FOLDER'],
                new_blank_pdf_filename,
            )
            blank_pdf_file.save(new_blank_pdf_path)
            new_file_paths.append(new_blank_pdf_path)

        old_docx_filename = form.docx_template_filename
        old_blank_pdf_filename = form.blank_pdf_filename
        form.title = title
        form.slug = slug
        form.state_id = state.id
        form.department_id = department.id
        form.language = language
        form.context_info = request.form.get('context_info', '').strip()
        form.process_steps = request.form.get('process_steps', '').strip()
        form.required_docs = request.form.get('required_docs', '').strip()

        if has_new_docx:
            form.docx_template_filename = new_docx_filename
            form.blank_pdf_filename = new_blank_pdf_filename or ''
            form.fields_json = json.dumps(refreshed_fields, ensure_ascii=False)
        elif has_new_blank_pdf:
            form.blank_pdf_filename = new_blank_pdf_filename

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            for path in new_file_paths:
                if os.path.isfile(path):
                    os.remove(path)
            app.logger.exception('Failed to update form %s.', form.id)
            flash('Could not save the form changes.', 'danger')
            return redirect(url_for('admin_edit_form', form_id=form.id))

        old_file_paths = []
        if has_new_docx:
            old_file_paths.append(resolve_uploaded_file('docx_templates', old_docx_filename))
        if has_new_docx or has_new_blank_pdf:
            old_file_paths.append(resolve_uploaded_file('blank_pdfs', old_blank_pdf_filename))
        for path in old_file_paths:
            if path and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    app.logger.exception('Could not remove replaced form file: %s', path)

        if has_new_docx:
            flash('DOCX template updated. Review and set the form fields.', 'success')
            return redirect(url_for('admin_map_fields', form_id=form.id))

        flash('Form updated successfully.', 'success')
        return redirect(url_for('admin_dashboard'))

    states = State.query.order_by(State.name.asc()).all()
    departments = Department.query.filter_by(
        state_id=form.state_id
    ).order_by(Department.name.asc()).all()
    return render_template(
        'admin/edit_form.html',
        form=form,
        states=states,
        departments=departments,
    )


@app.route("/admin/forms/<int:form_id>/delete", methods=["POST"])
@login_required
def admin_delete_form(form_id):
    form_obj = FormTemplate.query.get_or_404(form_id)
    db.session.delete(form_obj)
    db.session.commit()
    flash("Format deleted successfully.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route('/superadmin/users', methods=['GET', 'POST'])
@login_required
@super_admin_required
def superadmin_users():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '').strip()

        if User.query.filter_by(email=email).first():
            flash('This email is already registered.', 'danger')
        else:
            new_admin = User(name=name, email=email, role='admin', is_active_user=True)
            new_admin.set_password(password)
            db.session.add(new_admin)
            db.session.commit()
            flash(f'Admin "{name}" created successfully!', 'success')
        return redirect(url_for('superadmin_users'))

    users = User.query.order_by(User.created_at.desc()).all()
    return render_template('superadmin/users.html', users=users)


@app.route('/superadmin/users/toggle/<int:user_id>', methods=['POST'])
@login_required
@super_admin_required
def toggle_user_status(user_id):
    user = db.session.get(User, user_id)
    if not user or user.role == 'super_admin':
        flash('Super Admin status cannot be modified.', 'danger')
        return redirect(url_for('superadmin_users'))

    user.is_active_user = not user.is_active_user
    db.session.commit()
    status_text = 'activated' if user.is_active_user else 'deactivated'
    flash(f'User "{user.name}" has been {status_text}.', 'success')
    return redirect(url_for('superadmin_users'))


@app.route('/superadmin/masters', methods=['GET', 'POST'])
@login_required
@super_admin_required
def superadmin_masters():
    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'add_state':
            state_name = request.form.get('state_name', '').strip()
            state_code = request.form.get('state_code', '').strip().upper()
            if State.query.filter((State.name == state_name) | (State.code == state_code)).first():
                flash('This State or Code already exists.', 'danger')
            else:
                db.session.add(State(name=state_name, code=state_code))
                db.session.commit()
                flash(f'State "{state_name}" added successfully!', 'success')

        elif action == 'add_dept':
            state_id = request.form.get('state_id')
            dept_name = request.form.get('dept_name', '').strip()
            if state_id and dept_name:
                db.session.add(Department(name=dept_name, state_id=int(state_id)))
                db.session.commit()
                flash(f'Department "{dept_name}" added successfully!', 'success')

        return redirect(url_for('superadmin_masters'))

    states = State.query.order_by(State.name.asc()).all()
    return render_template('superadmin/masters.html', states=states)


def generate_unique_slug(title):
    base_slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')
    if not base_slug:
        base_slug = 'form'
    slug = base_slug
    counter = 1
    while FormTemplate.query.filter_by(slug=slug).first():
        slug = f"{base_slug}-{counter}"
        counter += 1
    return slug


@app.route('/api/departments/<int:state_id>')
@login_required
def get_departments_by_state(state_id):
    departments = Department.query.filter_by(state_id=state_id).order_by(Department.name.asc()).all()
    return jsonify([{'id': d.id, 'name': d.name} for d in departments])


@app.route('/admin/upload', methods=['GET', 'POST'])
@login_required
def admin_upload_form():
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        state_id = request.form.get('state_id')
        department_id = request.form.get('department_id')
        language = request.form.get('language', 'Marathi')
        context_info = request.form.get('context_info', '').strip()
        process_steps = request.form.get('process_steps', '').strip()
        required_docs = request.form.get('required_docs', '').strip()
        docx_file = request.files.get('docx_template')
        blank_pdf_file = request.files.get('blank_pdf')

        if not docx_file or not docx_file.filename.lower().endswith('.docx'):
            flash('Please upload a valid .docx template file.', 'danger')
            return redirect(url_for('admin_upload_form'))

        unique_docx_name = f"{uuid.uuid4().hex}_{secure_filename(docx_file.filename)}"
        docx_path = os.path.join(app.config['DOCX_UPLOAD_FOLDER'], unique_docx_name)
        docx_file.save(docx_path)

        unique_blank_pdf_name = ''
        if blank_pdf_file and blank_pdf_file.filename and blank_pdf_file.filename.lower().endswith('.pdf'):
            unique_blank_pdf_name = f"{uuid.uuid4().hex}_{secure_filename(blank_pdf_file.filename)}"
            blank_pdf_path = os.path.join(app.config['BLANK_PDF_FOLDER'], unique_blank_pdf_name)
            blank_pdf_file.save(blank_pdf_path)

        detected_fields = extract_docx_fields(docx_path)

        new_form = FormTemplate(
            title=title,
            slug=generate_unique_slug(title),
            language=language,
            state_id=int(state_id),
            department_id=int(department_id),
            context_info=context_info,
            process_steps=process_steps,
            required_docs=required_docs,
            blank_pdf_filename=unique_blank_pdf_name,
            docx_template_filename=unique_docx_name,
            fields_json=json.dumps(detected_fields, ensure_ascii=False),
            status='pending',
            created_by=current_user.id
        )
        db.session.add(new_form)
        db.session.commit()

        flash('.docx template uploaded! Set field Label, Type & Order.', 'success')
        return redirect(url_for('admin_dashboard'))

    states = State.query.order_by(State.name.asc()).all()
    first_state_depts = Department.query.filter_by(state_id=states[0].id).all() if states else []
    return render_template('admin/upload_form.html', states=states, departments=first_state_depts)


@app.route('/admin/map/<int:form_id>', methods=['GET', 'POST'])
@login_required
def admin_map_fields(form_id):
    form = db.session.get(FormTemplate, form_id)
    if not form:
        abort(404)

    if request.method == 'POST':
        fields_data = request.form.get('fields_json', '[]')
        try:
            json.loads(fields_data)
            form.fields_json = fields_data
            db.session.commit()
            flash('Field configuration saved successfully!', 'success')
        except ValueError:
            flash('Invalid field data format.', 'danger')
        return redirect(url_for('admin_map_fields', form_id=form.id))

    fields = get_sorted_fields(form)
    return render_template('admin/map_fields.html', form=form, fields=fields)


@app.route('/admin/toggle-verify/<int:form_id>', methods=['POST'])
@login_required
def admin_toggle_verify(form_id):
    form = db.session.get(FormTemplate, form_id)
    if not form:
        abort(404)

    form.status = 'verified' if form.status == 'pending' else 'pending'
    db.session.commit()
    flash(f'Form status updated to "{form.status.title()}".', 'success')
    return redirect(url_for('admin_dashboard'))


@app.route('/form/<int:form_id>')
def form_detail(form_id):
    form = FormTemplate.query.filter_by(id=form_id, status='verified').first_or_404()
    configured_fields = get_sorted_fields(form)
    docx_path = resolve_uploaded_file('docx_templates', form.docx_template_filename)
    salutation_placeholders = (
        get_salutation_placeholders(docx_path) if docx_path else set()
    )
    salutation_label = next(
        (
            field.get('label')
            for field in configured_fields
            if field.get('key') in salutation_placeholders and field.get('label')
        ),
        'संबोधन',
    )
    fields = [
        field for field in configured_fields
        if field.get('key') not in ('salutation', 'salutation_optional')
    ]
    return render_template(
        'public/detail.html',
        form=form,
        fields=fields,
        has_salutation=bool(salutation_placeholders),
        salutation_required='salutation' in salutation_placeholders,
        salutation_label=salutation_label,
    )


@app.route('/form/<int:form_id>/blank-pdf')
def download_blank_pdf(form_id):
    form = FormTemplate.query.filter_by(id=form_id, status='verified').first_or_404()

    blank_pdf_path = resolve_uploaded_file('blank_pdfs', form.blank_pdf_filename)
    if blank_pdf_path:
        return send_file(
            blank_pdf_path,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f'{form.slug}_blank.pdf'
        )

    if not form.docx_template_filename:
        flash('No .docx template attached to this form.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    docx_path = resolve_uploaded_file('docx_templates', form.docx_template_filename)
    if not docx_path:
        flash('.docx template file not found on server.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    fields = get_sorted_fields(form)
    blank_context = build_blank_context(fields)

    try:
        pdf_bytes = render_docx_to_pdf_bytes(docx_path, context_data=blank_context)
    except TemplateSyntaxError:
        flash('Could not generate blank PDF.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))
    except Exception:
        app.logger.exception('Failed to generate blank PDF from DOCX via LibreOffice.')
        flash('Could not generate blank PDF.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'{form.slug}_blank.pdf'
    )


@app.route('/form/<int:form_id>/generate', methods=['POST'])
def generate_filled_pdf(form_id):
    form = FormTemplate.query.filter_by(id=form_id, status='verified').first_or_404()
    fields = [
        field for field in get_sorted_fields(form)
        if field.get('key') not in ('salutation', 'salutation_optional')
    ]
    salutation = request.form.get('salutation', 'श्री')
    if salutation not in SALUTATIONS:
        salutation = 'श्री'

    if not form.docx_template_filename:
        flash('No .docx template attached to this form.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    docx_path = resolve_uploaded_file('docx_templates', form.docx_template_filename)
    if not docx_path:
        flash('.docx template file not found on server.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    salutation_placeholders = get_salutation_placeholders(docx_path)

    for idx, field in enumerate(fields):
        key = field.get('key') or f'field_{idx}'
        if is_optional_field_name(key):
            continue

        ftype = (field.get('type') or 'text').lower()
        if ftype in ('image', 'photo', 'signature'):
            continue
        else:
            val = request.form.get(key)
            if val is None:
                val = request.form.get(f'field_{idx}', '')
            if not val.strip():
                flash(f'Please fill: {field.get("label") or key}.', 'danger')
                return redirect(url_for('form_detail', form_id=form.id))

    def build_context(tpl, tmpdir):
        ctx = {}
        for idx, field in enumerate(fields):
            key = field.get('key') or f'field_{idx}'
            ftype = (field.get('type') or 'text').lower()
            input_name = field.get('key') or f'field_{idx}'

            if ftype in ('image', 'photo', 'signature'):
                uploaded = request.files.get(input_name) or request.files.get(f'field_{idx}')
                if uploaded and uploaded.filename:
                    img_bytes = uploaded.read()
                    if img_bytes:
                        img_path = os.path.join(tmpdir, f'{key}_{secure_filename(uploaded.filename)}')
                        with open(img_path, 'wb') as img_f:
                            img_f.write(img_bytes)
                        ctx[key] = build_passport_inline_image(tpl, img_path, tmpdir, field_key=key)
                    else:
                        ctx[key] = PHOTO_PLACEHOLDER_MARKER
                else:
                    ctx[key] = PHOTO_PLACEHOLDER_MARKER
            else:
                val = request.form.get(input_name)
                if val is None:
                    val = request.form.get(f'field_{idx}', '')
                cleaned_val = ' '.join(val.strip().split())
                if ftype == 'date' and re.fullmatch(r'\d{4}-\d{2}-\d{2}', cleaned_val):
                    yyyy, mm, dd = cleaned_val.split('-')
                    cleaned_val = f'{dd}-{mm}-{yyyy}'
                ctx[key] = cleaned_val
        for placeholder in salutation_placeholders:
            ctx[placeholder] = salutation
        return ctx

    try:
        pdf_bytes = render_docx_to_pdf_bytes(docx_path, context_builder=build_context)
    except TemplateSyntaxError:
        flash('Could not generate PDF from DOCX template.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))
    except Exception:
        app.logger.exception('Failed to generate PDF from DOCX via LibreOffice.')
        flash('Could not generate PDF from DOCX template.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    form.download_count = (form.download_count or 0) + 1
    db.session.commit()

    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'{form.slug}_filled.pdf'
    )


@app.route('/browse')
def browse():
    search_q = request.args.get('q', '').strip()
    state_id = request.args.get('state_id', type=int)
    dept_id = request.args.get('dept_id', type=int)
    language = request.args.get('language', '').strip()

    query = FormTemplate.query.filter_by(status='verified')

    if search_q:
        query = query.filter(FormTemplate.title.ilike(f'%{search_q}%'))
    if state_id:
        query = query.filter_by(state_id=state_id)
    if dept_id:
        query = query.filter_by(department_id=dept_id)
    if language:
        query = query.filter_by(language=language)

    forms = query.order_by(FormTemplate.download_count.desc(), FormTemplate.created_at.desc()).all()
    states = State.query.order_by(State.name.asc()).all()
    departments = Department.query.filter_by(state_id=state_id).order_by(Department.name.asc()).all() if state_id else Department.query.order_by(Department.name.asc()).all()

    return render_template(
        'public/browse.html',
        forms=forms,
        states=states,
        departments=departments,
        search_q=search_q,
        selected_state=state_id,
        selected_dept=dept_id,
        selected_lang=language
    )




@app.route('/formats')
def all_formats():
    q = request.args.get('q', '').strip()
    state_id = request.args.get('state_id', type=int)
    dept_id = request.args.get('dept_id', type=int)
    language = request.args.get('language', '').strip()

    query = FormTemplate.query.filter_by(status='verified')

    if q:
        search_pattern = f'%{q}%'
        query = query.outerjoin(State).outerjoin(Department).filter(
            db.or_(
                FormTemplate.title.ilike(search_pattern),
                State.name.ilike(search_pattern),
                Department.name.ilike(search_pattern)
            )
        )

    if state_id:
        query = query.filter(FormTemplate.state_id == state_id)
    if dept_id:
        query = query.filter(FormTemplate.department_id == dept_id)
    if language:
        query = query.filter(FormTemplate.language.ilike(language))

    forms = query.order_by(FormTemplate.id.desc()).all()
    states = State.query.order_by(State.name).all()
    departments = Department.query.order_by(Department.name).all()

    raw_langs = db.session.query(FormTemplate.language).filter(
        FormTemplate.status == 'verified',
        FormTemplate.language.isnot(None),
        FormTemplate.language != ''
    ).distinct().all()
    languages = [r[0] for r in raw_langs]

    return render_template(
        'public/formats.html',
        forms=forms,
        states=states,
        departments=departments,
        languages=languages,
        q=q,
        selected_state=state_id,
        selected_dept=dept_id,
        selected_language=language
    )



if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        seed_initial_data()
    app.run(debug=True)
