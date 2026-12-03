const splitForm = document.querySelector("#split-form");
const splitRegions = document.querySelector("#split-regions");
const splitTemplate = document.querySelector("#split-region-template");
const splitPreview = document.querySelector("#split-preview");
const splitImage = splitPreview.querySelector("img");
const canvas = splitPreview.querySelector("canvas");
const drawing = canvas.getContext("2d");
const addRegion = document.querySelector("#add-region");
const splitStatus = document.querySelector("#split-status");
const minimumRegions = Number(splitForm.dataset.minimum);
const regionLimit = Number(splitForm.dataset.limit);
const existingRegions = Array.from(document.querySelectorAll("[data-existing-region]"),
  element => element.dataset.existingRegion.split(",").map(value => Number(value) / 10));
let drag = null;

function regionInputs(row) {
  return Array.from(row.querySelectorAll("input"));
}

function boxFromPoints(start, end) {
  return [Math.min(start.x, end.x), Math.min(start.y, end.y), Math.max(start.x, end.x), Math.max(start.y, end.y)];
}

function drawBox(box, label, saved = false) {
  const [x, y, right, bottom] = box.map((value, index) => value * (index % 2 ? canvas.height : canvas.width) / 100);
  if (right <= x || bottom <= y) return;
  drawing.lineWidth = 2;
  drawing.strokeStyle = saved ? "#626a64" : "#145640";
  drawing.fillStyle = saved ? "#5d655c26" : "#66ab7f38";
  drawing.setLineDash(saved ? [6, 4] : []);
  drawing.fillRect(x, y, right - x, bottom - y);
  drawing.strokeRect(x, y, right - x, bottom - y);
  if (!label) return;
  drawing.font = "bold 14px sans-serif";
  drawing.fillStyle = "#145640";
  const badgeWidth = drawing.measureText(label).width + 10;
  drawing.fillRect(x, y, badgeWidth, 20);
  drawing.fillStyle = "white";
  drawing.fillText(label, x + 5, y + 14);
}

function redrawRegions() {
  canvas.width = splitImage.clientWidth;
  canvas.height = splitImage.clientHeight;
  for (const box of existingRegions) drawBox(box, "", true);
  Array.from(splitRegions.children).forEach((row, index) => {
    const inputs = regionInputs(row);
    if (inputs.every(input => input.value !== "" && input.validity.valid)) {
      drawBox(inputs.map(input => Number(input.value)), String(index + 1));
    }
  });
  if (drag) drawBox(boxFromPoints(drag.start, drag.end), "");
}

function refreshRegionControls() {
  const count = splitRegions.childElementCount;
  addRegion.disabled = count >= regionLimit;
  Array.from(splitRegions.children).forEach((row, index) => {
    row.querySelector("[data-number]").textContent = index + 1;
    row.querySelector("[data-remove-region]").hidden = count <= minimumRegions;
  });
  redrawRegions();
}

function appendRegion() {
  if (splitRegions.childElementCount >= regionLimit) return null;
  splitRegions.append(splitTemplate.content.cloneNode(true));
  refreshRegionControls();
  return splitRegions.lastElementChild;
}

function imagePoint(event) {
  const bounds = splitImage.getBoundingClientRect();
  const percentage = (distance, size) => Math.round(1000 * Math.max(0, Math.min(distance / size, 1))) / 10;
  return {x: percentage(event.clientX - bounds.left, bounds.width), y: percentage(event.clientY - bounds.top, bounds.height)};
}

addRegion.hidden = false;
addRegion.addEventListener("click", () => appendRegion()?.querySelector("input").focus());
splitRegions.addEventListener("click", event => {
  const remove = event.target.closest("[data-remove-region]");
  if (!remove || splitRegions.childElementCount <= minimumRegions) return;
  remove.closest("[data-region]").remove();
  refreshRegionControls();
  addRegion.focus();
});
splitRegions.addEventListener("input", redrawRegions);

splitPreview.addEventListener("pointerdown", event => {
  if (event.target !== splitImage || !splitImage.naturalWidth || !event.isPrimary || event.button !== 0) return;
  event.preventDefault();
  const start = imagePoint(event);
  drag = {id: event.pointerId, start, end: start};
  splitPreview.setPointerCapture(event.pointerId);
});
splitPreview.addEventListener("pointermove", event => {
  if (drag?.id !== event.pointerId) return;
  drag.end = imagePoint(event);
  redrawRegions();
});
splitPreview.addEventListener("pointerup", event => {
  if (drag?.id !== event.pointerId) return;
  const box = boxFromPoints(drag.start, imagePoint(event));
  drag = null;
  if (box[2] - box[0] < 2 || box[3] - box[1] < 2) {
    splitStatus.textContent = "영수증 한 장을 둘러싸도록 더 넓게 드래그하세요.";
    redrawRegions();
    return;
  }
  const row = Array.from(splitRegions.children).find(candidate => regionInputs(candidate).every(input => !input.value))
    || appendRegion();
  if (row) {
    regionInputs(row).forEach((input, index) => { input.value = box[index]; });
    splitStatus.textContent = `영수증 영역 ${row.querySelector("[data-number]").textContent}을 표시했습니다.`;
  } else {
    splitStatus.textContent = `한 번에 최대 ${regionLimit}개 영역을 저장할 수 있습니다.`;
  }
  redrawRegions();
});
splitPreview.addEventListener("lostpointercapture", () => {
  if (!drag) return;
  drag = null;
  redrawRegions();
});
new ResizeObserver(redrawRegions).observe(splitImage);
refreshRegionControls();
