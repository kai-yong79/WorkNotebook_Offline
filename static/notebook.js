document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
    event.preventDefault();
    return;
  }
  if (form.dataset.busy) {
    const button = event.submitter;
    if (!button || button.disabled) return;
    button.disabled = true;
    button.textContent = form.dataset.busy;
    form.setAttribute("aria-busy", "true");
  }
});

document.querySelector("[data-back]")?.addEventListener("click", () => history.back());

const fieldList = document.querySelector("#field-list");
const addField = document.querySelector("#add-field");
const fieldTemplate = document.querySelector("#field-template");
const sourceText = document.querySelector("#source-text");
const selectedText = document.querySelector("#selected-text");

function updateFieldLimit() {
  addField.disabled = fieldList.childElementCount >= 30;
  if (selectedText) {
    selectedText.disabled = addField.disabled || sourceText.selectionStart === sourceText.selectionEnd;
  }
}

function appendField(value = "", name = "") {
  for (const field of fieldList.querySelectorAll("[data-field]")) {
    const currentName = field.querySelector("[name=field_name]");
    if (name && currentName.value.trim() === name && field.querySelector("[name=field_value]").value.trim() === value) {
      currentName.focus();
      return;
    }
  }
  if (fieldList.childElementCount >= 30) return;
  const row = fieldTemplate.content.cloneNode(true);
  const input = row.querySelector("[name=field_name]");
  input.value = name.slice(0, 60);
  row.querySelector("[name=field_value]").value = value.slice(0, 1000);
  fieldList.append(row);
  input.focus();
  updateFieldLimit();
}

if (fieldList && addField && fieldTemplate) {
  updateFieldLimit();
  addField.addEventListener("click", () => appendField());
  sourceText?.addEventListener("select", updateFieldLimit);
  selectedText?.addEventListener("click", () => {
    const value = sourceText.value.slice(sourceText.selectionStart, sourceText.selectionEnd);
    if (value.trim()) appendField(value.trim());
  });
  for (const option of document.querySelectorAll("[data-label-choice]")) {
    option.addEventListener("click", () => appendField(option.dataset.valueChoice, option.dataset.labelChoice));
  }
  fieldList.addEventListener("click", (event) => {
    const remove = event.target.closest("[data-remove-field]");
    if (remove) {
      remove.closest("[data-field]").remove();
      updateFieldLimit();
      addField.focus();
    }
  });
}

for (const [selector, inputId, property] of [
  ["[data-day-choice]", "document-day", "dayChoice"],
  ["[data-type-choice]", "receipt-category", "typeChoice"],
]) {
  const input = document.getElementById(inputId);
  if (!input) continue;
  for (const option of document.querySelectorAll(selector)) {
    option.addEventListener("click", () => {
      input.value = option.dataset[property];
      input.focus();
    });
  }
}
