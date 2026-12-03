const ladderForm = document.querySelector("#ladder-form");
const countInput = document.querySelector("#ladder-count");
const fields = document.querySelector("#ladder-fields");
const board = document.querySelector("#ladder-scroll");
const playersRow = document.querySelector("#ladder-players");
const outcomesRow = document.querySelector("#ladder-outcomes");
const canvas = document.querySelector("#ladder-canvas");
const message = document.querySelector("#ladder-message");
const reveal = document.querySelector("#ladder-reveal");
const results = document.querySelector("#ladder-results");

const lines = Array.from({ length: 10 }, () => ({ player: "", result: "" }));
let activeGame = null;

function randomBelow(limit) {
  const bound = Math.floor(0x100000000 / limit) * limit;
  const value = new Uint32Array(1);
  do crypto.getRandomValues(value); while (value[0] >= bound);
  return value[0] % limit;
}

function swap(array, index, next) {
  [array[index], array[next]] = [array[next], array[index]];
}

function createLadder(count) {
  const top = Array.from({ length: count }, (_, index) => index);
  const target = [...top];
  for (let index = count - 1; index > 0; index--) {
    swap(target, index, randomBelow(index + 1));
  }

  const current = [...top];
  const rungs = [];
  function rung(index) {
    rungs.push(index);
    swap(current, index, index + 1);
  }
  for (let index = 0; index < Math.max(8, count * 2); index++) {
    rung(randomBelow(count - 1));
  }
  for (let targetIndex = 0; targetIndex < count; targetIndex++) {
    let position = current.indexOf(target[targetIndex]);
    while (position > targetIndex) {
      rung(--position);
    }
  }
  return { rungs, assignment: top.map(player => current.indexOf(player)) };
}

function inputFor(key, label, index) {
  const wrapper = document.createElement("label");
  const name = document.createElement("span");
  name.className = "sr-only";
  name.textContent = label + " " + (index + 1);
  const input = document.createElement("input");
  input.required = true;
  input.maxLength = 32;
  input.placeholder = name.textContent;
  input.value = lines[index][key];
  input.addEventListener("input", () => { lines[index][key] = input.value; });
  wrapper.append(name, input);
  return wrapper;
}

function showInputs() {
  fields.replaceChildren();
  const headings = ["참가자", "결과"].map(label => {
    const text = document.createElement("strong");
    text.textContent = label;
    return text;
  });
  fields.append(...headings);
  for (let index = 0; index < Number(countInput.value); index++) {
    fields.append(inputFor("player", "참가자", index), inputFor("result", "결과", index));
  }
}

function ladderPath(player, rungs) {
  let position = player;
  return rungs.map(rung => {
    const previous = position;
    if (position === rung) position++;
    else if (position === rung + 1) position--;
    return [previous, position];
  });
}

function drawGame(selected = null) {
  const { rungs, setup } = activeGame;
  const context = canvas.getContext("2d");
  const width = canvas.width;
  const height = Math.max(225, rungs.length * 16 + 32);
  canvas.height = height;
  const x = index => width * (index + 0.5) / setup.length;
  const y = index => 14 + (height - 28) * (index + 1) / (rungs.length + 1);
  context.lineCap = "round";
  context.lineJoin = "round";
  context.strokeStyle = "#668178";
  context.lineWidth = 2.6;
  context.beginPath();
  for (let index = 0; index < setup.length; index++) {
    context.moveTo(x(index), 5);
    context.lineTo(x(index), height - 5);
  }
  rungs.forEach((rung, index) => {
    context.moveTo(x(rung), y(index));
    context.lineTo(x(rung + 1), y(index));
  });
  context.stroke();
  if (selected === null) return;

  context.strokeStyle = "#087b5c";
  context.lineWidth = 6;
  context.beginPath();
  context.moveTo(x(selected), 5);
  ladderPath(selected, rungs).forEach(([previous, destination], index) => {
    context.lineTo(x(previous), y(index));
    context.lineTo(x(destination), y(index));
  });
  context.lineTo(x(activeGame.assignment[selected]), height - 5);
  context.stroke();
}

function showSelection(selected) {
  const row = activeGame.setup[selected];
  const outcome = activeGame.assignment[selected];
  message.textContent = row.player + " → " + activeGame.setup[outcome].result;
  [...playersRow.children].forEach((button, index) => button.setAttribute("aria-pressed", String(index === selected)));
  [...outcomesRow.children].forEach((label, index) => label.classList.toggle("is-selected", index === outcome));
  drawGame(selected);
}

countInput.addEventListener("change", () => {
  showInputs();
  activeGame = null;
  board.hidden = reveal.hidden = results.hidden = true;
  message.textContent = "참가자와 결과를 입력하면 여기에 사다리가 표시됩니다.";
});

ladderForm.addEventListener("submit", event => {
  event.preventDefault();
  const count = Number(countInput.value);
  const setup = lines.slice(0, count).map(line => ({ player: line.player.trim(), result: line.result.trim() }));
  const empty = setup.findIndex(row => !row.player || !row.result);
  if (empty !== -1) {
    message.textContent = "참가자와 결과를 모두 입력해 주세요.";
    fields.querySelectorAll("input")[empty * 2 + Number(Boolean(setup[empty].player))].focus();
    return;
  }

  activeGame = { ...createLadder(count), setup };
  playersRow.replaceChildren();
  outcomesRow.replaceChildren();
  results.replaceChildren();
  setup.forEach((row, index) => {
    const player = document.createElement("button");
    player.type = "button";
    player.className = "button secondary";
    player.textContent = row.player;
    player.setAttribute("aria-pressed", "false");
    player.addEventListener("click", () => showSelection(index));
    const outcome = document.createElement("span");
    outcome.textContent = row.result;
    playersRow.append(player);
    outcomesRow.append(outcome);
    const result = document.createElement("li");
    result.textContent = row.player + " → " + setup[activeGame.assignment[index]].result;
    results.append(result);
  });
  board.hidden = false;
  reveal.hidden = false;
  results.hidden = true;
  reveal.setAttribute("aria-expanded", "false");
  reveal.textContent = "전체 결과 보기";
  message.textContent = "참가자 이름을 누르면 사다리 경로와 결과가 표시됩니다.";
  drawGame();
  playersRow.firstElementChild.focus();
});

reveal.addEventListener("click", () => {
  if (!activeGame) return;
  results.hidden = !results.hidden;
  reveal.setAttribute("aria-expanded", String(!results.hidden));
  reveal.textContent = results.hidden ? "전체 결과 보기" : "전체 결과 숨기기";
});

showInputs();
