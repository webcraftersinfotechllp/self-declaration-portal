document.addEventListener("DOMContentLoaded", () => {
  const pdfStage = document.getElementById("pdfStage");
  const pdfPageImg = document.getElementById("pdfPageImg");
  const boxesOverlay = document.getElementById("boxesOverlay");
  const selectionBox = document.getElementById("selectionBox");
  const pageSelect = document.getElementById("pageSelect");
  const fieldsJsonInput = document.getElementById("fieldsJsonInput");
  const mappedFieldsList = document.getElementById("mappedFieldsList");
  const fieldCount = document.getElementById("fieldCount");

  const fieldModal = document.getElementById("fieldModal");
  const fieldType = document.getElementById("fieldType");
  const fieldLabel = document.getElementById("fieldLabel");
  const fieldFontSize = document.getElementById("fieldFontSize");
  const fontSizeGroup = document.getElementById("fontSizeGroup");
  const cancelBoxBtn = document.getElementById("cancelBoxBtn");
  const confirmBoxBtn = document.getElementById("confirmBoxBtn");

  const formId = pdfStage.dataset.formId;
  let currentPage = 0;
  let fields = [];
  try {
    fields = JSON.parse(fieldsJsonInput.value || "[]");
  } catch (e) {
    fields = [];
  }

  let isDrawing = false;
  let startX = 0;
  let startY = 0;
  let pendingBox = null;

  function renderAll() {
    boxesOverlay.innerHTML = "";
    mappedFieldsList.innerHTML = "";
    fieldCount.textContent = fields.length;
    fieldsJsonInput.value = JSON.stringify(fields);

    fields.forEach((f, idx) => {
      // Sidebar item
      const item = document.createElement("div");
      item.className = "field-item";
      item.innerHTML = `
                <div class="field-meta">
                    <strong>${f.label}</strong>
                    <span class="field-type-badge">${f.type} • Page ${f.page + 1}</span>
                </div>
                <button type="button" class="btn-remove-field" data-index="${idx}">Delete</button>
            `;
      mappedFieldsList.appendChild(item);

      // Overlay box on active page
      if (f.page === currentPage) {
        const box = document.createElement("div");
        box.className = `mapped-box type-${f.type}`;
        box.style.left = f.x + "%";
        box.style.top = f.y + "%";
        box.style.width = f.w + "%";
        box.style.height = f.h + "%";
        box.textContent = f.label;
        boxesOverlay.appendChild(box);
      }
    });

    document.querySelectorAll(".btn-remove-field").forEach((btn) => {
      btn.addEventListener("click", () => {
        const index = parseInt(btn.dataset.index, 10);
        fields.splice(index, 1);
        renderAll();
      });
    });
  }

  pdfStage.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    const rect = pdfStage.getBoundingClientRect();
    isDrawing = true;
    startX = e.clientX - rect.left;
    startY = e.clientY - rect.top;

    selectionBox.style.left = startX + "px";
    selectionBox.style.top = startY + "px";
    selectionBox.style.width = "0px";
    selectionBox.style.height = "0px";
    selectionBox.style.display = "block";
  });

  window.addEventListener("mousemove", (e) => {
    if (!isDrawing) return;
    const rect = pdfStage.getBoundingClientRect();
    const currX = Math.max(0, Math.min(e.clientX - rect.left, rect.width));
    const currY = Math.max(0, Math.min(e.clientY - rect.top, rect.height));

    const left = Math.min(startX, currX);
    const top = Math.min(startY, currY);
    const width = Math.abs(currX - startX);
    const height = Math.abs(currY - startY);

    selectionBox.style.left = left + "px";
    selectionBox.style.top = top + "px";
    selectionBox.style.width = width + "px";
    selectionBox.style.height = height + "px";
  });

  window.addEventListener("mouseup", (e) => {
    if (!isDrawing) return;
    isDrawing = false;

    const rect = pdfStage.getBoundingClientRect();
    const boxRect = selectionBox.getBoundingClientRect();
    selectionBox.style.display = "none";

    if (boxRect.width < 12 || boxRect.height < 10) return;

    pendingBox = {
      page: currentPage,
      x: Number((((boxRect.left - rect.left) / rect.width) * 100).toFixed(2)),
      y: Number((((boxRect.top - rect.top) / rect.height) * 100).toFixed(2)),
      w: Number(((boxRect.width / rect.width) * 100).toFixed(2)),
      h: Number(((boxRect.height / rect.height) * 100).toFixed(2)),
    };

    fieldType.value = "text";
    fieldLabel.value = "";
    fontSizeGroup.style.display = "block";
    fieldModal.style.display = "flex";
    fieldLabel.focus();
  });

  fieldType.addEventListener("change", () => {
    fontSizeGroup.style.display = fieldType.value === "text" ? "block" : "none";
    if (fieldType.value === "photo" && !fieldLabel.value) {
      fieldLabel.value = "Applicant Photo";
    } else if (fieldType.value === "signature" && !fieldLabel.value) {
      fieldLabel.value = "Applicant Signature";
    }
  });

  cancelBoxBtn.addEventListener("click", () => {
    pendingBox = null;
    fieldModal.style.display = "none";
  });

  confirmBoxBtn.addEventListener("click", () => {
    if (!pendingBox) return;
    const label = fieldLabel.value.trim() || "Untitled Field";

    fields.push({
      id: "field_" + Date.now(),
      type: fieldType.value,
      label: label,
      font_size: parseInt(fieldFontSize.value, 10) || 11,
      ...pendingBox,
    });

    pendingBox = null;
    fieldModal.style.display = "none";
    renderAll();
  });

  pageSelect.addEventListener("change", () => {
    currentPage = parseInt(pageSelect.value, 10);
    pdfPageImg.src = `/admin/pdf-page-image/${formId}/${currentPage}`;
    renderAll();
  });

  renderAll();
});
