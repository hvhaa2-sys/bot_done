(() => {
  const dialog = document.currentScript.previousElementSibling;
  if (typeof dialog?.showModal !== "function") return;

  const find = selector => dialog.querySelector(selector);
  const grid = find(".range-days");
  const monthSelect = find("[data-month-select]");
  const yearSelect = find("[data-year-select]");
  const dayMs = 86400000;
  const today = dialog.dataset.today;
  const dateLabel = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", year:"numeric", timeZone:"UTC"});
  const shortLabel = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"short", timeZone:"UTC"});
  const monthLabel = new Intl.DateTimeFormat("ru-RU", {month:"long", timeZone:"UTC"});
  const asDate = iso => new Date(iso + "T00:00:00Z");
  const isoDate = d => d.toISOString().slice(0, 10);
  const shift = (iso, days) => new Date(asDate(iso).getTime() + days * dayMs);
  const inBounds = d => d.getUTCFullYear() >= 1 && d.getUTCFullYear() <= 9999;
  const firstOf = iso => iso.slice(0, 7) + "-01";
  function adjacent(month, offset) {
    const d = asDate(month);
    d.setUTCMonth(d.getUTCMonth() + offset);
    return d;
  }
  function lastOf(month) {
    const d = adjacent(month, 1);
    d.setUTCDate(0);
    return isoDate(d);
  }
  function label(a, b) {
    if (!a || !b) return "Выбрать даты";
    if (a === b) return dateLabel.format(asDate(a));
    const first = a.slice(0,7) === b.slice(0,7) ? Number(a.slice(-2))
      : a.slice(0,4) === b.slice(0,4) ? shortLabel.format(asDate(a)) : dateLabel.format(asDate(a));
    return first + " – " + dateLabel.format(asDate(b));
  }
  for (let i=0; i<12; i++) {
    const name = monthLabel.format(new Date(Date.UTC(2026, i, 1)));
    monthSelect.add(new Option(name[0].toUpperCase() + name.slice(1), String(i + 1)));
  }
  let active, month, pending;
  function enabled(iso) {
    return (!active.start.min || iso >= active.start.min) && (!active.end.max || iso <= active.end.max);
  }
  function showMonth(next, focusDay) {
    month = firstOf(next);
    const year = Number(month.slice(0,4)), number = Number(month.slice(5,7));
    const last = lastOf(month);
    yearSelect.replaceChildren();
    for (let y=Math.max(1, year-5); y<=Math.min(9999,year+5); y++) yearSelect.add(new Option(String(y), String(y)));
    yearSelect.value = String(year);
    monthSelect.value = String(number);
    find("[data-prev]").disabled = month === "0001-01-01" || Boolean(active.start.min && firstOf(active.start.min) >= month);
    find("[data-next]").disabled = month === "9999-12-01" || Boolean(active.end.max && firstOf(active.end.max) <= month);
    find("[data-whole]").disabled = !enabled(month) || !enabled(last);
    const start = pending || active.start.value, end = pending ? "" : active.end.value;
    find(".range-hint").textContent = pending
      ? "Начало " + shortLabel.format(asDate(pending)) + ". Выберите последний день."
      : "Выберите первый день кампании.";
    const anchor = shortcutStart();
    for (const button of dialog.querySelectorAll("[data-length]")) {
      const finish = shift(anchor, Number(button.dataset.length)-1);
      button.disabled = !inBounds(finish) || !enabled(anchor) || !enabled(isoDate(finish));
    }
    const fragment = document.createDocumentFragment();
    const weekday = (asDate(month).getUTCDay()+6)%7;
    for (let i=0;i<weekday;i++) fragment.append(document.createElement("span"));
    if (!focusDay || !focusDay.startsWith(month.slice(0,7)) || !enabled(focusDay)) {
      focusDay = [start, today, active.start.min, month].find(d => d && firstOf(d) === month && enabled(d));
    }
    for (let n=1; n<=Number(last.slice(-2)); n++) {
      const iso = month.slice(0,8) + String(n).padStart(2,"0");
      const button = document.createElement("button");
      button.type = "button"; button.dataset.day = iso; button.textContent = String(n);
      button.disabled = !enabled(iso);
      button.tabIndex = iso === focusDay ? 0 : -1;
      button.setAttribute("aria-label", dateLabel.format(asDate(iso)));
      button.setAttribute("aria-pressed", String(iso === start || iso === end));
      if (iso > start && iso < end) button.dataset.between = "";
      if (iso === today) button.setAttribute("aria-current", "date");
      fragment.append(button);
    }
    grid.replaceChildren(fragment);
  }
  function shortcutStart() {
    if (pending) return pending;
    return [active.start.value, today, active.start.min, month].find(d => d && firstOf(d) === month && enabled(d)) || month;
  }
  function apply(a,b) {
    const field = active;
    if (!enabled(a) || !enabled(b) || b < a) return;
    field.start.value = a; field.end.value = b;
    field.trigger.textContent = label(a,b);
    dialog.close();
    if (field.auto) field.form.requestSubmit();
  }
  function moveMonth(target, focusDay) {
    if (!inBounds(target)) return;
    let next = firstOf(isoDate(target));
    if (active.start.min && next < firstOf(active.start.min)) next = firstOf(active.start.min);
    if (active.end.max && next > firstOf(active.end.max)) next = firstOf(active.end.max);
    showMonth(next,focusDay);
  }
  function open(field) {
    if (dialog.open) return;
    active = field; pending = "";
    const seed = field.start.value || dialog.dataset.month;
    moveMonth(asDate(seed),field.start.value);
    dialog.showModal();
    grid.querySelector('[tabindex="0"]')?.focus({preventScroll:true});
  }
  function pick(iso) {
    if (pending && iso >= pending) return apply(pending,iso);
    pending = iso;
    showMonth(iso,iso);
    grid.querySelector('[tabindex="0"]').focus({preventScroll:true});
  }
  grid.addEventListener("click", e => {
    const button = e.target.closest("[data-day]");
    if (button && !button.disabled) pick(button.dataset.day);
  });
  grid.addEventListener("keydown", e => {
    const iso = e.target.dataset.day;
    if (!iso) return;
    const weekday = (asDate(iso).getUTCDay()+6)%7;
    const offsets = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-7, ArrowDown:7, Home:-weekday, End:6-weekday};
    if (!Object.hasOwn(offsets,e.key)) return;
    e.preventDefault();
    const next = shift(iso,offsets[e.key]);
    if (!inBounds(next) || !enabled(isoDate(next))) return;
    moveMonth(next,isoDate(next));
    grid.querySelector('[tabindex="0"]')?.focus();
  });
  find("[data-prev]").onclick = () => moveMonth(adjacent(month,-1));
  find("[data-next]").onclick = () => moveMonth(adjacent(month,1));
  function jump() {
    moveMonth(asDate(yearSelect.value.padStart(4,"0")+"-"+monthSelect.value.padStart(2,"0")+"-01"));
  }
  monthSelect.onchange = jump; yearSelect.onchange = jump;
  find("[data-whole]").onclick = () => apply(month,lastOf(month));
  for (const button of dialog.querySelectorAll("[data-length]")) {
    button.onclick = () => {
      const a = shortcutStart();
      apply(a,isoDate(shift(a,Number(button.dataset.length)-1)));
    };
  }
  find("[data-close]").onclick = () => dialog.close();
  dialog.addEventListener("click", e => {
    if (e.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) dialog.close();
  });
  for (const field of document.querySelectorAll("[data-range]")) {
    const form = field.closest("form"), start = form.elements.start, end = form.elements.end;
    const trigger = field.querySelector(".range-trigger");
    const control = {form,start,end,trigger,auto:form.matches(".cat-tools")};
    trigger.textContent = label(start.value,end.value);
    trigger.onclick = () => open(control);
    for (const input of [start,end]) input.addEventListener("invalid", e => {e.preventDefault();open(control)});
    field.querySelector(".range-native").hidden = true;
    trigger.hidden = false;
    form.classList.add("range-ready");
  }
})();
