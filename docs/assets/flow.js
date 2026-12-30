import { cutBird, drawBird } from "./origami.js";

const story = document.querySelector(".cf-story");
const stage = story.querySelector(".cf-stage");
const cover = story.querySelector(".cf-cover");
const canvas = cover.querySelector("canvas");
const ctx = canvas.getContext("2d");
const poster = cover.querySelector(".cf-poster");
const runtime = cover.querySelector(".cf-runtime");
const heading = runtime.querySelector("strong");
const caption = runtime.querySelector("p");
const units = runtime.querySelectorAll(".cf-unit");
const buttons = runtime.querySelectorAll("button");
const intro = stage.querySelector(".cf-intro");
const logo = intro.querySelector("img");
const header = document.querySelector(".md-header");
const footer = document.querySelector(".cf-footer");
const body = document.body;
const motion = matchMedia("(prefers-reduced-motion: no-preference)");
const clamp = n => Math.min(1, Math.max(0, n));
const mix = (a, b, n) => a + (b - a) * n;
const smooth = (n, a, b) => {
  const t = clamp((n - a) / (b - a));
  return t * t * (3 - 2 * t);
};
const color = (a, b, t) => "rgb(" + a.map((v, i) => Math.round(mix(v, b[i], t))).join(",") + ")";
const yellow = [255, 207, 10], black = [12, 12, 13], white = [255, 255, 255];
const timeline = [.46, .60, .74, .88];
const phaseDuration = 1350;
// 每幕停在完整构图上。碎片从字标飞向依赖图，直到初始化完成才停下。
const scenes = [
  { end: 0 },
  { end: .1, duration: 950 },
  { end: .22, duration: 1000 },
  { end: timeline[1], duration: 2700 },
  { end: timeline[2], duration: phaseDuration },
  { end: timeline[3], duration: phaseDuration },
  { end: 1, duration: 850 }
];
const lastScene = scenes.length - 1;
let scene = location.hash === "#install" ? lastScene : 0;
let progress = scenes[scene].end;
let frame = 0;
let width, height, ratio, pieces;
let cx, cy, scale, posterScale, baseline, branchHeight;

function resize() {
  body.style.setProperty("--nav-height", header.getBoundingClientRect().height + "px");
  if (!motion.matches) return;
  width = stage.clientWidth;
  height = stage.clientHeight;
  ratio = Math.min(2, devicePixelRatio, Math.sqrt(3200000 / (width * height)));
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  ctx.scale(ratio, ratio);
  cx = width * .5;
  cy = height * .44;
  scale = Math.min(width * (width < 720 ? .9 : .65) / 560, height * .79 / 460);
  posterScale = Math.min(scale * .82, width * .455 / 560);
  baseline = height * .565;
  branchHeight = Math.min(height * .106, width * .18);
  units.forEach((unit, i) => {
    unit.style.left = [13, 50, 50, 87][i] + "%";
    unit.style.top = baseline + [0, -1, 1, 0][i] * branchHeight + "px";
  });
  render(progress);
}

function layer(el, opacity, offset = 0) {
  el.style.opacity = opacity;
  el.style.visibility = opacity ? "visible" : "hidden";
  el.style.translate = "0 " + offset + "px";
  el.inert = opacity < .5;
}

// 固定种子让前进、后退、跳转和调整窗口时的纸片一一对应。
function fragments() {
  let seed = 42;
  const random = () => {
    seed = Math.imul(seed, 1664525) + 1013904223 | 0;
    return (seed >>> 0) / 4294967296;
  };
  return cutBird().map(part => ({
    ...part, u: random(), v: random() - .5, side: random() < .5 ? 1 : -1,
    turn: random() * 12 - 6, depth: random(), delay: .5 * random() + part.x / 1150,
    color: part.colors[Math.floor(random() * part.colors.length)]
  }));
}

// 在同一条曲线上采样碎片的落点和生命周期光信号。
function fork(u) {
  return smooth(u, .19, .365) * (1 - smooth(u, .635, .81));
}

function scatter(p, size) {
  pieces ??= fragments();
  const burst = smooth(p, .24, .47);
  const align = smooth(p, .345, .48);
  ctx.save();
  for (const piece of pieces) {
    const { x, y, u, v, side, depth, turn, points } = piece;
    const fly = smooth(burst, .34 * piece.delay, .91);
    const angle = fly * turn + align * side;
    const lift = Math.sin(fly * Math.PI);
    const end = u * 1.12 - .06;
    const wave = Math.sin(7 * end + 3.5 * fly + v * 2) * (1 - align);
    const destY = baseline + side * fork(end) * branchHeight;
    const px = mix(cx + (x - 288) * size, width * end, fly) + lift * turn * width * .042;
    const py = mix(cy + (y - 226) * size, destY, fly)
      + (wave * .21 + v * .45) * height * fly * (1 - align) + v * (12 - 9 * align) * fly;
    const spread = size * (1.03 + lift * (depth * 2.6 - .55));
    const sx = Math.cos(angle), sy = Math.sin(angle);
    const length = mix(spread, .95, align), breadth = mix(spread, .15, align) * Math.cos(fly * (3 + depth * 12));
    ctx.setTransform(ratio * sx * length, ratio * sy * length, -ratio * sy * breadth, ratio * sx * breadth, ratio * px, ratio * py);
    ctx.fillStyle = fly > .25 + depth * .5 ? (depth > .68 ? "#fff0a4" : "#ffb500") : piece.color;
    ctx.globalAlpha = smooth(p, .24, .274) * (1 - smooth(p, .422 + depth * .056, .498));
    ctx.beginPath();
    ctx.moveTo(points[0][0], points[0][1]);
    ctx.lineTo(points[1][0], points[1][1]);
    ctx.lineTo(points[2][0], points[2][1]);
    ctx.fill();
  }
  ctx.restore();
}

function origami(p) {
  const fold = smooth(p, 0, .095) - smooth(p, .135, .21);
  const gather = smooth(fold, .31, .98);
  const reveal = smooth(p, .129, .215);
  const size = mix(mix(scale, posterScale, reveal), Math.min(width * .5, height * .41) / 468, fold);
  cover.style.setProperty("--reveal", reveal * (1 - smooth(p, .25, .325)));
  cover.style.setProperty("--rise", (1 - reveal) * .15 * height + "px");
  const mark = smooth(gather, .77, 1);
  if (mark < 1 && p < .29) {
    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(.13 * Math.sin(fold * Math.PI));
    ctx.scale(size, size);
    ctx.translate(-288, -226);
    ctx.globalAlpha = (1 - mark) * (1 - smooth(p, .255, .287));
    drawBird(ctx, fold, gather, ratio * size);
    ctx.restore();
  }
  if (mark && logo.naturalWidth) {
    const side = 468 * size;
    ctx.save();
    ctx.globalAlpha = mark;
    ctx.shadowColor = "#73360050";
    ctx.shadowBlur = 15 * ratio;
    ctx.shadowOffsetY = 12 * ratio;
    ctx.drawImage(logo, cx - side / 2, cy - side / 2, side, side);
    ctx.restore();
  }
}

function light(x, y, radius) {
  const glow = ctx.createRadialGradient(x, y, 0, x, y, radius);
  glow.addColorStop(0, "#fff");
  glow.addColorStop(.12, "#ffdf5f");
  glow.addColorStop(.35, "#ffac0060");
  glow.addColorStop(1, "#ff9d0000");
  ctx.fillStyle = glow;
  ctx.fillRect(x - radius, y - radius, radius * 2, radius * 2);
}

function drawRoute(u, side, offset, opacity) {
  const x = u * width;
  const y = baseline + side * branchHeight * fork(u);
  const tail = .12;
  const paths = new Path2D();
  for (let i = 0; i <= 200; i++) {
    const t = i / 200;
    paths.lineTo(t * width, baseline + side * (branchHeight * fork(t) + offset));
  }
  const gradient = ctx.createLinearGradient(0, 0, width, 0);
  const stops = [0, Math.max(0, u - tail), u, Math.min(1, u + tail), 1];
  const colors = ["#ffae0070", "#ffb100", "#fff4ad", "#ffb100", "#ffae0070"];
  stops.forEach((t, i) => gradient.addColorStop(t, colors[i]));
  ctx.strokeStyle = gradient;
  ctx.lineWidth = offset ? .8 : 2.65;
  ctx.globalAlpha = opacity * (offset ? .25 : .95);
  ctx.stroke(paths);
  if (offset) return;
  ctx.globalAlpha = opacity * .085;
  for (const thickness of [7, 13, 23]) {
    ctx.lineWidth = thickness;
    ctx.stroke(paths);
  }
  ctx.globalAlpha = opacity;
  light(x, y, Math.min(47, width * .047));
  ctx.fillStyle = "#fff";
  ctx.beginPath();
  ctx.ellipse(x, y, 11, 4, 0, 0, 2 * Math.PI);
  ctx.fill();
}

function lifecycle(p, opacity) {
  const phase = p <= timeline[1] ? 0 : p <= timeline[2] ? 1 : 2;
  const t = smooth(p, timeline[phase], timeline[phase + 1]);
  const u = mix(.035, .965, phase === 2 ? 1 - t : t);
  const active = buttons[phase];
  if (heading.textContent !== active.textContent) {
    heading.textContent = active.textContent;
    caption.textContent = active.dataset.caption;
    buttons.forEach((button, i) => button.setAttribute("aria-current", i === phase ? "step" : "false"));
  }
  runtime.style.setProperty("--played", (phase + t) / 3 * 100 + "%");
  ctx.save();
  ctx.globalAlpha = opacity;
  const grid = ctx.createLinearGradient(0, .26 * height, 0, .84 * height);
  grid.addColorStop(0, "#ffffff00");
  grid.addColorStop(.5, "#ffffff1b");
  grid.addColorStop(1, "#ffffff00");
  ctx.strokeStyle = grid;
  ctx.beginPath();
  const gap = width < 650 ? 22 : 36;
  for (let x = .5; x < width; x += gap) { ctx.moveTo(x, 0); ctx.lineTo(x, height); }
  for (let y = .5; y < height; y += gap) { ctx.moveTo(0, y); ctx.lineTo(width, y); }
  ctx.stroke();
  ctx.globalCompositeOperation = "lighter";
  for (const side of [-1, 1]) {
    for (const delta of [-6, -3, 4, 9, 0]) drawRoute(u, side, delta, opacity);
  }
  ctx.strokeStyle = "#ffcf654d";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(width * u, height * .325);
  ctx.lineTo(width * u, height * .805);
  ctx.stroke();
  const nodes = [[.13, 0], [.5, -1], [.5, 1], [.87, 0]];
  nodes.forEach(([x, side]) => {
    const y = baseline + branchHeight * side;
    const lit = x <= u;
    if (lit) light(x * width, y, 17);
    ctx.beginPath();
    ctx.arc(x * width, y, 4.2, 0, Math.PI * 2);
    ctx.fillStyle = lit ? "#fff" : "#97671c";
    ctx.fill();
  });
  ctx.restore();
}

function render(p) {
  progress = p;
  const dim = smooth(p, .287, .325);
  const end = smooth(p, .886, .958);
  const dark = body.dataset.mdColorScheme === "slate";
  const finish = dark ? [25, 26, 30] : white;
  const shade = dim < .4 ? color(yellow, [250, 137, 0], dim / .4)
    : color([250, 137, 0], black, (dim - .4) / .6);
  body.style.setProperty("--film-bg", end ? color(black, finish, end) : shade);
  body.classList.toggle("cf-finished", p > .935);
  const inverse = dim - (dark ? 0 : end) > .56;
  body.style.setProperty("--film-ink", inverse ? "#fff" : "#17140e");
  body.style.setProperty("--inverse", inverse ? 1 : 0);
  stage.style.setProperty("--sun", 1 - dim);
  stage.style.setProperty("--ember", dim * (1 - smooth(p, .337, .398)));
  const graph = smooth(p, .411, .456) * (1 - smooth(p, .88, .929));
  layer(poster, 1 - smooth(p, .256, .315));
  layer(runtime, graph);
  runtime.style.setProperty("--labels", smooth(p, .448, .47));
  layer(intro, smooth(p, .935, .99), (1 - end) * 55);
  layer(footer, smooth(p, .944, 1));
  cover.hidden = p >= .958;
  ctx.clearRect(0, 0, width, height);
  if (p >= .958) return;
  if (p < .33) origami(p);
  else cover.style.setProperty("--reveal", 0);
  if (p > .24 && p < .498) scatter(p, posterScale);
  if (graph) lifecycle(p, graph);
}

// 手势只选方向，整段动画按时间播放。倒放沿用同一段的时长和轨迹。
function play(target, from, duration) {
  cancelAnimationFrame(frame);
  scene = target;
  const end = scenes[scene].end;
  const start = performance.now();
  function tick(time) {
    const t = clamp((time - start) / duration);
    if (t === 1) {
      frame = 0;
      render(end);
      return;
    }
    render(mix(from, end, t));
    frame = requestAnimationFrame(tick);
  }
  frame = requestAnimationFrame(tick);
}

function step(direction) {
  const target = scene + direction;
  if (frame || !scenes[target]) return;
  play(target, progress, scenes[Math.max(scene, target)].duration);
}

function jump(target) {
  cancelAnimationFrame(frame);
  frame = 0;
  scene = target;
  progress = scenes[scene].end;
  if (motion.matches) render(progress);
}

buttons.forEach((button, i) => button.addEventListener("click", () => {
  const target = scenes.findIndex(scene => scene.end === timeline[i + 1]);
  play(target, timeline[i], phaseDuration);
}));
poster.querySelector("button").addEventListener("click", () => step(1));
cover.querySelector(".cf-skip").addEventListener("click", event => {
  event.preventDefault();
  jump(lastScene);
  intro.querySelector("button").focus({ preventScroll: true });
});

function canPage() {
  return motion.matches && !document.querySelector("#__drawer:checked, #__search:checked");
}

// 末幕恢复网页原生滚动，回到安装区顶部才允许向上翻回动画。
function nativeScroll(direction) {
  return scene === lastScene && !frame && (direction > 0 || window.scrollY > 0);
}

// 触控板松手后还有惯性事件。连续的一串只触发一次，播放期间也不排队。
let lastWheel = -Infinity, travel = 0, consumed = false;
function onWheel(event) {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.defaultPrevented ||
      Math.abs(event.deltaY) <= Math.abs(event.deltaX) || !canPage()) return;
  if (event.timeStamp - lastWheel > 160) {
    travel = 0;
    consumed = false;
  }
  lastWheel = event.timeStamp;
  if (nativeScroll(event.deltaY)) {
    consumed = true;
    return;
  }
  event.preventDefault();
  if (consumed || frame) {
    consumed = true;
    return;
  }
  travel += event.deltaY * (event.deltaMode === 0 ? 1 : 16);
  if (Math.abs(travel) >= 10) {
    consumed = true;
    step(Math.sign(travel));
  }
}

function onKey(event) {
  if (event.ctrlKey || event.metaKey || event.altKey || event.defaultPrevented || !canPage() ||
      event.target.closest("input, textarea, select, [contenteditable], .md-select") ||
      (event.key === " " && event.target.closest("a, button"))) return;
  const direction = { ArrowDown: 1, PageDown: 1, ArrowUp: -1, PageUp: -1, " ": event.shiftKey ? -1 : 1 }[event.key];
  if (!direction && event.key !== "Home" && event.key !== "End") return;
  if (direction && nativeScroll(direction)) return;
  if (event.key === "End" && scene === lastScene && !frame) return;
  event.preventDefault();
  if (event.repeat) return;
  if (direction) step(direction);
  else jump(event.key === "Home" ? 0 : lastScene);
}

let touch;
stage.addEventListener("touchstart", event => {
  touch = event.touches.length === 1 && canPage() && !frame && !nativeScroll(-1) ? event.touches[0] : null;
}, { passive: true });
stage.addEventListener("touchend", event => {
  if (!touch || !canPage()) return;
  const end = event.changedTouches[0];
  const dy = touch.clientY - end.clientY;
  if (Math.abs(dy) > 36 && Math.abs(dy) > Math.abs(touch.clientX - end.clientX)) step(Math.sign(dy));
  touch = null;
}, { passive: true });
stage.addEventListener("touchcancel", () => { touch = null; });

function redraw() {
  if (motion.matches && !frame) render(progress);
}
function setup() {
  body.classList.toggle("cf-cinema", motion.matches);
  cover.hidden = !motion.matches;
  if (!motion.matches) {
    jump(scene);
    body.classList.remove("cf-finished");
    layer(intro, 1);
    layer(footer, 1);
  }
  resize();
}
if (ctx) {
  setup();
  const sizes = new ResizeObserver(resize);
  sizes.observe(stage);
  sizes.observe(header);
  new MutationObserver(redraw).observe(body, { attributes: true, attributeFilter: ["data-md-color-scheme"] });
  motion.addEventListener("change", setup);
  window.addEventListener("hashchange", () => {
    if (location.hash === "#install") jump(lastScene);
    else if (!location.hash) jump(0);
  });
  window.addEventListener("wheel", onWheel, { passive: false });
  window.addEventListener("keydown", onKey);
  logo.addEventListener("load", redraw);
}
