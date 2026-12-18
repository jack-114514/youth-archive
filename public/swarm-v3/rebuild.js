// Independent implementation of the Swarm Rebuild choreography for INTO.
const heroSelector = ".ix-hero.is-active";
const blockers = ".ix-welcome-layer, .ix-modal, [aria-modal='true']";
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const colors = ["#d7f98a", "#98ddff", "#ffa2c8", "#ffd187", "#bfacff", "#83ecd5", "#ffa88e", "#c2e9ff"];
const segmenter = typeof Intl.Segmenter === "function" ? new Intl.Segmenter(undefined, { granularity: "grapheme" }) : null;
const leadIn = 550;
const clamp = (value) => Math.min(1, Math.max(0, value));
const ease = (value) => value * value * (3 - 2 * value);
const mix = (a, b, t) => a + (b - a) * t;

function textGlyphs(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  const glyphs = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const style = getComputedStyle(node.parentElement);
    const value = node.textContent;
    const segments = segmenter ? Array.from(segmenter.segment(value), ({ segment }) => segment) : Array.from(value);
    let offset = 0;
    for (const char of segments) {
      range.setStart(node, offset);
      offset += char.length;
      range.setEnd(node, offset);
      const rect = range.getBoundingClientRect();
      if (rect.width < .1 || rect.height < .1) continue;
      glyphs.push({
        char, x: rect.left, y: rect.top + rect.height / 2, w: rect.width, h: rect.height,
        font: [style.fontStyle, style.fontWeight, style.fontSize, style.fontFamily].join(" "),
        color: style.color,
      });
    }
  }
  return glyphs;
}

function makeBlueprint(site, hero, scroller, viewport) {
  const elements = new Set();
  const jobs = (scope, selector, kind, scrolls = true) => Array.from(scope.querySelectorAll(selector)).flatMap((element) => {
    const rect = element.getBoundingClientRect();
    const style = getComputedStyle(element.closest("nav") ?? element);
    if (rect.width < 5 || rect.height < 5 || elements.has(element) ||
        style.visibility !== "visible" || Number(style.opacity) === 0) return [];
    elements.add(element);
    const glyphs = kind === "type" ? textGlyphs(element) : [];
    const duration = glyphs.length ? Math.max(420, Math.min(2100, glyphs.length * 36)) : kind === "image" ? 480 : 540;
    return [{ element, kind, rect, glyphs, duration, scrolls, done: false }];
  });

  const header = site.querySelector(".ix-header");
  const profile = site.querySelector(".ix-archive-profile");
  const frames = jobs(site, ".ix-header, .ix-archive-profile", "box", false);
  const details = [
    ...(header ? [
      ...jobs(header, ".ix-header-leading, nav > a", "type", false),
      ...jobs(header, ".ix-header-actions > :is(button,.ix-music-player)", "box", false),
    ] : []),
    ...(profile ? [
      ...jobs(profile, ".ix-profile-portrait", "image", false),
      ...jobs(profile, ":scope > :is(.ix-profile-visitor,.ix-profile-stats,.ix-profile-enter,.ix-profile-tags)", "box", false),
      ...jobs(profile, ":scope > :is(p,.ix-profile-title,.ix-profile-edition)", "type", false),
    ] : []),
  ];
  const heroImage = jobs(hero, ".ix-hero-media > :is(img,video)", "image");
  const heroText = jobs(hero, ".ix-hero-copy :is(h1,p,.ix-hero-edition), .ix-hero-caption-panel", "type");
  const buttons = jobs(hero, ".ix-hero-buttons > :is(a,button)", "box");
  const pane = scroller === document.scrollingElement ? null : scroller.getBoundingClientRect();
  const cameraTop = Math.max(90, (pane?.top ?? 0) + (header?.offsetHeight ?? 0) + 18);
  const heroTop = hero.getBoundingClientRect().top - cameraTop;
  const stages = heroTop > 80 ? [
    { title: "搭建档案封面", y: 0, waves: [frames, details] },
    { title: "搭建首页", y: heroTop, waves: [heroImage, [...heroText, ...buttons]] },
  ] : [{ title: "搭建首页", y: 0, waves: [frames, [...heroImage, ...details], [...heroText, ...buttons]] }];
  const rows = [];
  for (const card of site.querySelectorAll(".ix-bento-overview .ix-bento-card")) {
    const rect = card.getBoundingClientRect();
    if (rect.width < 5 || rect.height < 5) continue;
    const last = rows.at(-1);
    if (last && Math.abs(last.top - rect.top) < 28) last.cards.push(card);
    else rows.push({ top: rect.top, cards: [card] });
  }
  const cardBoxes = jobs(site, ".ix-bento-overview .ix-bento-card", "box");
  for (const row of rows) {
    const boxes = cardBoxes.filter(({ element }) => row.cards.includes(element));
    stages.push({
      title: "绘制档案卡片", y: row.top - cameraTop,
      waves: [
        boxes,
        row.cards.flatMap((card) => jobs(card, ":scope > :is(img,video)", "image")),
        row.cards.flatMap((card) => jobs(card, ":scope > div > :is(p,h2,h3,span)", "type")),
      ],
    });
  }
  const footer = site.querySelector(".ix-home-footer");
  if (footer) {
    stages.push({
      title: "写下页尾", y: scroller.scrollHeight - (pane?.height ?? viewport),
      waves: [jobs(site, ".ix-home-footer", "box"), jobs(footer, ":scope > :is(strong,p,div)", "type")],
    });
  }
  return { elements, stages };
}

function schedule(stages, maxScroll) {
  let time = leadIn;
  let previousY = 0;
  return stages.map((stage, index) => {
    const y = Math.max(0, Math.min(maxScroll, stage.y));
    const travel = index === 0 ? 0 : Math.min(1080, 440 + Math.abs(y - previousY) * .28);
    const start = time;
    time += travel;
    const assigned = colors.map(() => []);
    for (const wave of stage.waves) {
      const ready = colors.map(() => time);
      for (const [index, job] of wave.entries()) {
        const worker = ready.indexOf(Math.min(...ready));
        const arrival = ready[worker] + 165 + index % colors.length * 24;
        const end = arrival + job.duration;
        assigned[worker].push({ ...job, arrival, start: ready[worker], end });
        ready[worker] = end + 85;
      }
      time = Math.max(...ready);
    }
    const plan = { ...stage, start, end: time + 150, travel, assigned, previousY, y };
    previousY = y;
    time = plan.end;
    return plan;
  });
}

function cursor(ctx, x, y, color, mode) {
  ctx.save();
  ctx.translate(x, y);
  ctx.scale(1.18, 1.18);
  ctx.beginPath();
  if (mode === "type") {
    ctx.moveTo(-4, -9);
    ctx.lineTo(4, -9);
    ctx.moveTo(0, -9);
    ctx.lineTo(0, 9);
    ctx.moveTo(-4, 9);
    ctx.lineTo(4, 9);
  } else if (mode === "box") {
    ctx.moveTo(-9, 0);
    ctx.lineTo(9, 0);
    ctx.moveTo(0, -9);
    ctx.lineTo(0, 9);
  } else {
    ctx.moveTo(0, 0);
    ctx.lineTo(3, 18);
    ctx.lineTo(8, 11);
    ctx.lineTo(16, 8);
    ctx.closePath();
    ctx.fillStyle = color;
    ctx.fill();
  }
  ctx.strokeStyle = "#10201f";
  ctx.lineWidth = 4;
  ctx.stroke();
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.5;
  ctx.stroke();
  ctx.restore();
}

function endPoint(job, scroll) {
  const { rect, glyphs, kind } = job;
  const shift = job.scrolls ? scroll : 0;
  const last = glyphs.at(-1);
  if (last) return { x: last.x + last.w, y: last.y - shift };
  if (kind === "image") {
    return {
      x: rect.left + rect.width * .5 + Math.min(rect.width * .38, 112) / 2,
      y: rect.top - shift + rect.height * .48 + Math.min(rect.height * .56, 76) / 2,
    };
  }
  return { x: rect.right, y: rect.bottom - shift };
}

function makeLayer(width, height) {
  const canvas = document.createElement("canvas");
  canvas.width = Math.ceil(width);
  canvas.height = Math.ceil(height);
  return canvas.getContext("2d");
}

function drawText(ctx, job, count, shift) {
  if (count === 0) return;
  if (!job.textLayer) {
    const x = Math.min(job.rect.left, ...job.glyphs.map((glyph) => glyph.x)) - 8;
    const y = Math.min(job.rect.top, ...job.glyphs.map((glyph) => glyph.y - glyph.h / 2)) - 8;
    const right = Math.max(job.rect.right, ...job.glyphs.map((glyph) => glyph.x + glyph.w)) + 12;
    const bottom = Math.max(job.rect.bottom, ...job.glyphs.map((glyph) => glyph.y + glyph.h / 2)) + 8;
    job.textLayer = { x, y, ctx: makeLayer(right - x, bottom - y), written: 0 };
    job.textLayer.ctx.textBaseline = "middle";
  }
  const layer = job.textLayer;
  for (; layer.written < count; layer.written++) {
    const glyph = job.glyphs[layer.written];
    layer.ctx.font = glyph.font;
    layer.ctx.fillStyle = glyph.color;
    layer.ctx.fillText(glyph.char, glyph.x - layer.x, glyph.y - layer.y);
  }
  ctx.drawImage(layer.ctx.canvas, layer.x, layer.y - shift);
}

function work(ctx, job, t, scroll, color) {
  const { rect, glyphs, kind } = job;
  const shift = job.scrolls ? scroll : 0;
  const y = rect.top - shift;
  const x = rect.left;
  if (glyphs.length) {
    const count = Math.floor(glyphs.length * t);
    drawText(ctx, job, count, shift);
    const glyph = glyphs[Math.max(0, count - 1)];
    return { x: glyph.x + (count ? glyph.w : 0), y: glyph.y - shift, mode: "type" };
  }
  if (kind === "image") {
    const thumbnail = Math.min(rect.width * .38, 112);
    const thumbnailHeight = Math.min(rect.height * .56, 76);
    const dropX = x + rect.width * .5;
    const dropY = y + rect.height * .48;
    const px = dropX - (1 - ease(t)) * 96;
    const py = dropY - (1 - ease(t)) * 42;
    ctx.strokeStyle = color;
    ctx.setLineDash([5, 4]);
    ctx.strokeRect(x + 1, y + 1, rect.width - 2, rect.height - 2);
    ctx.setLineDash([]);
    if (!job.thumbnail) {
      const media = job.element.matches("img,video") ? job.element : job.element.querySelector("img,video");
      if (media?.naturalWidth || media?.readyState >= 2) {
        const preview = makeLayer(thumbnail, thumbnailHeight);
        preview.drawImage(media, 0, 0, preview.canvas.width, preview.canvas.height);
        job.thumbnail = preview.canvas;
      }
    }
    if (job.thumbnail) {
      ctx.drawImage(job.thumbnail, px - thumbnail / 2, py - thumbnailHeight / 2, thumbnail, thumbnailHeight);
    } else {
      ctx.fillStyle = "#27433e";
      ctx.fillRect(px - thumbnail / 2, py - thumbnailHeight / 2, thumbnail, thumbnailHeight);
    }
    ctx.strokeRect(px - thumbnail / 2, py - thumbnailHeight / 2, thumbnail, thumbnailHeight);
    return { x: px + thumbnail / 2, y: py + thumbnailHeight / 2 };
  }
  const w = rect.width * ease(t);
  const h = rect.height * ease(t);
  ctx.fillStyle = "#192f2c";
  ctx.fillRect(x, y, w, h);
  ctx.strokeStyle = color;
  ctx.strokeRect(x, y, w, h);
  if (w > 36 && h > 20) {
    ctx.font = "11px monospace";
    ctx.fillStyle = color;
    ctx.fillText(Math.round(w) + " × " + Math.round(h), x + 6, y + 13);
  }
  return { x: x + w, y: y + h, mode: "box" };
}

function run(dialog, site, hero, close) {
  const canvas = dialog.querySelector("canvas");
  const ctx = canvas.getContext("2d");
  const { width, height } = canvas.getBoundingClientRect();
  if (!ctx || width < 1 || height < 1) {
    close();
    return () => {};
  }
  const scale = Math.min(devicePixelRatio || 1, 1.25);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  ctx.scale(scale, scale);
  const pane = hero.closest(".ix-scroll-pane");
  const scroller = pane && /auto|scroll/.test(getComputedStyle(pane).overflowY) ? pane : document.scrollingElement;
  const originalScroll = scroller.scrollTop;
  scroller.setAttribute("data-swarm-scroll", "");
  scroller.scrollTop = 0;
  const { elements, stages } = makeBlueprint(site, hero, scroller, height);
  const plans = schedule(stages, scroller.scrollHeight - scroller.clientHeight);
  const end = plans.at(-1).end;
  for (const element of elements) element.dataset.swarmBuild = "waiting";
  document.documentElement.classList.add("into-swarm-playing");
  const meter = dialog.querySelector("i");
  const status = dialog.querySelector("strong");
  let previousFrame = performance.now();
  let elapsed = 0;
  let scroll = 0;
  let frame;
  let sceneIndex = 0;

  function place(job) {
    if (job.done) return;
    job.element.dataset.swarmBuild = "placed";
    job.textLayer = null;
    job.thumbnail = null;
    job.done = true;
  }

  function paint(now) {
    // Catch up gradually after a stalled frame or a suspended tab.
    elapsed += Math.max(0, Math.min(now - previousFrame, 42));
    previousFrame = now;
    if (elapsed >= end + 160) {
      close(true);
      return;
    }
    while (sceneIndex < plans.length - 1 && elapsed >= plans[sceneIndex].end) {
      for (const tasks of plans[sceneIndex].assigned) {
        for (const job of tasks) place(job);
      }
      sceneIndex++;
    }
    const scene = plans[sceneIndex];
    const camera = scene.travel ? ease(clamp((elapsed - scene.start) / scene.travel)) : 1;
    const nextScroll = Math.round(mix(scene.previousY, scene.y, camera));
    if (nextScroll !== scroll) {
      scroller.scrollTop = nextScroll;
      scroll = nextScroll;
    }
    ctx.clearRect(0, 0, width + 1, height + 1);
    if (status.textContent !== scene.title) status.textContent = scene.title;
    const pointers = [];
    scene.assigned.forEach((tasks, index) => {
      const color = colors[index];
      const home = {
        x: width / 2 + (index % 4 - 1.5) * Math.min(width * .12, 62),
        y: height * .42 + Math.floor(index / 4) * 45 + (index % 2) * 8,
      };
      let point = home;
      let previous = home;
      let opacity = sceneIndex === 0 ? 1 - ease(clamp((elapsed - leadIn) / 190)) : 0;
      for (const job of tasks) {
        if (elapsed < job.start) break;
        if (elapsed >= job.end) {
          place(job);
          previous = endPoint(job, scroll);
          const release = clamp((elapsed - job.end) / 230);
          point = previous;
          opacity = 1 - ease(release);
          if (release < .58 && job.kind !== "type") {
            ctx.beginPath();
            ctx.arc(previous.x, previous.y, 4 + release * 24, 0, Math.PI * 2);
            ctx.strokeStyle = color;
            ctx.globalAlpha = 1 - release / .58;
            ctx.stroke();
            ctx.globalAlpha = 1;
          }
          continue;
        }
        const shift = job.scrolls ? scroll : 0;
        if (elapsed < job.arrival) {
          const progress = clamp((elapsed - job.start) / (job.arrival - job.start));
          const t = ease(progress);
          const target = job.glyphs[0] ?? { x: job.rect.left, y: job.rect.top };
          if (opacity === 0 && sceneIndex > 0) {
            previous = { x: target.x - 24 - index * 5, y: target.y - shift - 25 };
          }
          opacity = Math.max(opacity, clamp(progress * 3));
          point = { x: mix(previous.x, target.x, t), y: mix(previous.y, target.y - shift, t) };
        } else {
          opacity = 1;
          point = work(ctx, job, clamp((elapsed - job.arrival) / job.duration), scroll, color);
        }
        break;
      }
      if (opacity > 0) pointers.push({ ...point, color, opacity });
    });
    for (const point of pointers) {
      ctx.globalAlpha = point.opacity;
      cursor(ctx, Math.min(width - 16, Math.max(4, point.x)), Math.min(height - 18, Math.max(6, point.y)), point.color, point.mode);
    }
    ctx.globalAlpha = 1;
    meter.style.transform = "scaleX(" + clamp(elapsed / end) + ")";
    frame = requestAnimationFrame(paint);
  }

  paint(previousFrame);
  return (completed) => {
    cancelAnimationFrame(frame);
    for (const element of elements) delete element.dataset.swarmBuild;
    if (!completed) scroller.scrollTop = originalScroll;
    scroller.removeAttribute("data-swarm-scroll");
    document.documentElement.classList.remove("into-swarm-playing");
  };
}

if ("showModal" in HTMLDialogElement.prototype && CSS.supports("selector(:has(*))")) {
  const style = document.createElement("link");
  style.rel = "stylesheet";
  style.href = new URL("./rebuild.css", import.meta.url).href;
  style.addEventListener("load", () => {
    const launch = document.createElement("button");
    launch.className = "into-swarm-launch";
    launch.type = "button";
    launch.setAttribute("aria-haspopup", "dialog");
    launch.innerHTML = '<span aria-hidden="true">✧</span> 重建首页';
    launch.addEventListener("click", () => {
      const hero = document.querySelector(heroSelector);
      const site = hero?.closest(".ix-site");
      if (!site || reducedMotion.matches || document.querySelector(blockers)) return;
      const dialog = document.createElement("dialog");
      dialog.className = "into-swarm-dialog";
      dialog.setAttribute("aria-label", "光标重建首页");
      dialog.innerHTML = '<canvas aria-hidden="true"></canvas>' +
        '<div class="into-swarm-tools"><div><small>INTO / 制作现场</small>' +
        '<strong role="status">光标就位</strong></div><button type="button" autofocus>结束演示</button><i aria-hidden="true"></i></div>';
      const events = new AbortController();
      const options = { signal: events.signal };
      let completed = false;
      let stop = () => {};
      const close = (finished) => {
        completed = finished === true;
        dialog.close();
      };
      dialog.addEventListener("close", () => {
        stop(completed);
        events.abort();
        dialog.remove();
      }, { once: true });
      dialog.querySelector("button").addEventListener("click", close, options);
      window.addEventListener("resize", close, options);
      window.addEventListener("popstate", close, options);
      reducedMotion.addEventListener("change", close, options);
      dialog.addEventListener("wheel", (event) => event.preventDefault(), { ...options, passive: false });
      document.body.append(dialog);
      dialog.showModal();
      stop = run(dialog, site, hero, close);
    });
    document.body.append(launch);
  }, { once: true });
  document.head.append(style);
}
