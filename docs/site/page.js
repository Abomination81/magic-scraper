// Keep the table, export previews and source view tied to the same five demo fields.
const get = id => document.getElementById(id);
const rows = [...document.querySelectorAll("#fields tbody tr")];
const record = Object.fromEntries(rows.map(row => [row.cells[0].textContent, row.cells[1].textContent]));

function select(button) {
  button.closest(".sample, .terminal").querySelector(".copy").textContent = "Copy";
  for (const item of button.parentElement.querySelectorAll("button")) {
    item.setAttribute("aria-pressed", String(item === button));
  }
}

function inspect(row) {
  for (const item of rows) {
    item.querySelector("button").setAttribute("aria-pressed", String(item === row));
  }
  get("source").textContent = row.dataset.source;
}

for (const row of rows) {
  const button = document.createElement("button");
  button.textContent = row.cells[0].textContent;
  button.setAttribute("aria-controls", "source");
  row.cells[0].replaceChildren(button);
  row.addEventListener("click", () => inspect(row));
}
get("source").parentElement.hidden = false;
inspect(rows.find(row => row.cells[0].textContent === "price"));

function csvLine(values) {
  return values.map(value => /[",\r\n]/.test(value) ? '"' + value.replaceAll('"', '""') + '"' : value).join(",");
}

for (const button of get("formats").children) {
  button.addEventListener("click", () => {
    select(button);
    const format = button.textContent;
    get("fields").hidden = format !== "Fields";
    get("hint").hidden = format !== "Fields";
    get("export").hidden = format === "Fields";
    get("record").textContent = format === "JSON" ? JSON.stringify(record, null, 2)
      : [Object.keys(record), Object.values(record)].map(csvLine).join("\r\n");
  });
}
get("formats").hidden = get("hint").hidden = false;

const unix = get("commands").textContent;
for (const button of get("platforms").children) {
  button.hidden = false;
  button.addEventListener("click", () => {
    select(button);
    get("commands").textContent = button.textContent === "Windows"
      ? unix.replace("python3", "py -3.12").replace("source .venv/bin/activate\n", "")
        .replaceAll("\npython -m", "\n.\\.venv\\Scripts\\python.exe -m")
      : unix;
  });
}

for (const button of document.querySelectorAll("[data-copy]")) {
  let reset;
  button.hidden = false;
  button.addEventListener("click", async () => {
    const code = get(button.dataset.copy);
    try {
      await navigator.clipboard.writeText(code.textContent);
      button.textContent = "Copied";
      get("message").textContent = "Copied to clipboard.";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      button.textContent = "Selected";
      get("message").textContent = "Text selected. Use your device’s copy command.";
    }
    clearTimeout(reset);
    reset = setTimeout(() => {
      button.textContent = "Copy";
      get("message").textContent = "";
    }, 1800);
  });
}
