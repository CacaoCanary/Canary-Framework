// MkDocs 构建每种语言的独立页面，交互只增强当前页面。
(() => {
  const zh = document.documentElement.lang.startsWith("zh");
  const t = (cn, en) => zh ? cn : en;
  const progress = document.querySelector(".cf-progress");
  if (progress) {
    const update = () => {
      const height = document.documentElement.scrollHeight - innerHeight;
      progress.style.transform = "scaleX(" + (height > 0 ? scrollY / height : 0) + ")";
    };
    window.addEventListener("scroll", update, { passive: true });
    window.addEventListener("resize", update);
    update();
  }

  document.querySelectorAll("[data-install]").forEach(button => {
    const code = button.querySelector("code");
    const status = button.querySelector("small");
    let timer;
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(code.textContent);
        status.textContent = t("已复制", "Copied");
      } catch {
        window.getSelection().selectAllChildren(code);
        status.textContent = t("请手动复制", "Copy selected text");
      }
      clearTimeout(timer);
      timer = setTimeout(() => { status.textContent = ""; }, 2200);
    });
  });

  // 同一程序的代码和实测输出在文档中相邻，长代码块允许直接跳到结果再返回。
  document.querySelectorAll(".language-python.highlight + .language-text.highlight").forEach(output => {
    const source = output.previousElementSibling.querySelector(".filename");
    const result = output.querySelector(".filename");
    if (!source || !result) return;
    const addJump = (from, to, text) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "cf-jump";
      button.textContent = text;
      button.addEventListener("click", () => {
        to.scrollIntoView({ block: "start" });
        to.querySelector("button").focus({ preventScroll: true });
      });
      from.append(button);
    };
    addJump(source, result, t("查看输出 ↓", "Output ↓"));
    addJump(result, source, t("返回代码 ↑", "Code ↑"));
  });

  // 圆角顶栏的折射只在边缘发生。尺寸或系统偏好变化时才生成位移图。
  const pane = document.querySelector(".md-header__inner");
  const field = document.querySelector("#cf-optics feImage");
  const refraction = matchMedia("(min-width: 52em) and (forced-colors: none) and (prefers-reduced-transparency: no-preference)");
  if (pane && field && "ResizeObserver" in window && CSS.supports("backdrop-filter", "url(#cf-optics)")) {
    const canvas = document.createElement("canvas");
    const context = canvas.getContext("2d");
    function drawLens() {
      if (!refraction.matches || !context || !pane.offsetWidth || !pane.offsetHeight) {
        pane.classList.remove("cf-lens");
        return;
      }
      const width = canvas.width = pane.offsetWidth;
      const height = canvas.height = pane.offsetHeight;
      const radius = height / 2;
      const pixels = context.createImageData(width, height);
      // 红、绿通道以 128 为中点，分别记录法线在横纵方向的位移。
      for (let y = 0; y < height; y++) {
        const dy = y + .5 - radius;
        for (let x = 0; x < width; x++) {
          const dx = x + .5 - Math.min(width - radius, Math.max(radius, x + .5));
          const distance = Math.hypot(dx, dy);
          const depth = Math.min(1, Math.max(0, (radius - distance) / 10));
          const angle = Math.acos(depth);
          const bend = Math.tan(angle - Math.asin(Math.sin(angle) / 1.48));
          const shift = 98 * (1 - depth) * bend / Math.max(distance, .1);
          const i = (y * width + x) * 4;
          pixels.data[i] = 128 - dx * shift;
          pixels.data[i + 1] = 128 - dy * shift;
          pixels.data[i + 3] = 255;
        }
      }
      context.putImageData(pixels, 0, 0);
      field.setAttribute("href", canvas.toDataURL());
      pane.classList.add("cf-lens");
    }
    new ResizeObserver(drawLens).observe(pane);
    refraction.addEventListener("change", drawLens);
  }

  const art = document.querySelector(".cf-art");
  if (art) {
    const motion = matchMedia("(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)");
    let frame;
    function reset() {
      cancelAnimationFrame(frame);
      frame = null;
      for (const key of ["--pan", "--tilt", "--turn"]) art.style.removeProperty(key);
    }
    const hero = art.parentElement;
    hero.addEventListener("pointermove", event => {
      if (!motion.matches || frame) return;
      frame = requestAnimationFrame(() => {
        frame = null;
        const rect = hero.getBoundingClientRect();
        const x = (event.clientX - rect.left) / rect.width - .5;
        const y = (event.clientY - rect.top) / rect.height - .5;
        art.style.setProperty("--pan", x * 21 + "px");
        art.style.setProperty("--tilt", y * 17 + "px");
        art.style.setProperty("--turn", x * 5 + "deg");
      });
    }, { passive: true });
    hero.addEventListener("pointerleave", reset);
    motion.addEventListener("change", reset);
  }

  // 四列对应图中的 Config、Database、Cache、Service。图只演示一种合法的调度顺序。
  const start = [
    ["idle idle idle idle", "@init", t("全部初始化完成后才能开始启动。", "All initialization must finish before startup.")],
    ["busy idle idle idle", "@start", t("先启动两条分支共用的 Config。", "Start Config once for both branches.")],
    ["ready busy busy idle", "@start", t("Database 和 Cache 可以并行启动。", "Database and Cache can start in parallel.")],
  ];
  const success = [
    ...start,
    ["ready ready ready busy", "@start", t("两个依赖都已就绪，启动 Service。", "Both dependencies are ready. Start Service.")],
    ["ready ready ready busy", "@stop", t("Service 先停止，此时依赖仍可用。", "Stop Service while its dependencies are available.")],
    ["ready busy busy idle", "@stop", t("两条分支现在都可以释放资源。", "Both branches can release their resources.")],
    ["idle idle idle idle", "@stop", t("最后释放 Config。本次运行结束，再运行需创建新根。", "Release Config last. This run is finished. Use a fresh root for another run.")],
  ];
  const failure = [
    ...start,
    ["ready ready failed idle", "@start", t("Cache 启动失败，Service 不会启动。", "Cache failed. Service cannot start.")],
    ["ready ready failed idle", "@stop", t("Cache 清理自己已获取的资源。", "Cache cleans up partially acquired resources.")],
    ["ready busy idle idle", "@stop", t("Database 也完成自己的清理。", "Database completes its cleanup.")],
    ["idle idle idle idle", "@stop", t("Config 释放后，启动错误传给调用方。", "Release Config, then propagate the startup error.")],
  ];
  document.querySelectorAll("[data-graph]").forEach(graph => {
    const nodes = graph.querySelectorAll(".cf-node");
    const play = graph.querySelector(".cf-play");
    const toggle = graph.querySelector(".cf-failure");
    const slider = graph.querySelector("input");
    const step = graph.querySelector("[data-step]");
    let frames = success;
    let timer;
    const show = index => {
      const [states, phase, caption] = frames[index];
      slider.value = index;
      if (step) step.textContent = [index + 1, frames.length].map(n => String(n).padStart(2, "0")).join(" / ");
      slider.setAttribute("aria-valuetext", phase + " " + caption);
      slider.style.setProperty("--fraction", 100 * index / slider.max + "%");
      states.split(" ").forEach((state, i) => { nodes[i].dataset.state = state; });
      graph.classList.toggle("is-stopping", phase === "@stop");
      graph.querySelector(".cf-caption b").textContent = phase;
      graph.querySelector(".cf-caption span").textContent = caption;
    };
    const pause = () => {
      clearInterval(timer);
      timer = null;
      play.classList.remove("is-playing");
      play.setAttribute("aria-label", t("播放", "Play"));
    };
    slider.addEventListener("input", () => { pause(); show(slider.valueAsNumber); });
    toggle.addEventListener("click", () => {
      pause();
      frames = frames === success ? failure : success;
      toggle.setAttribute("aria-pressed", frames === failure);
      show(frames === failure ? 3 : 2);
    });
    play.addEventListener("click", () => {
      if (timer) return pause();
      if (slider.valueAsNumber === frames.length - 1) show(0);
      play.classList.add("is-playing");
      play.setAttribute("aria-label", t("暂停", "Pause"));
      timer = setInterval(() => {
        show(slider.valueAsNumber + 1);
        if (slider.valueAsNumber === frames.length - 1) pause();
      }, 2000);
    });
    show(slider.valueAsNumber);
    graph.querySelector(".cf-player").hidden = false;
  });

  document.querySelectorAll(".cf-timing").forEach(chart => {
    const inputs = chart.querySelectorAll("input");
    const [database, cache, serial, parallel] = chart.querySelectorAll("output");
    const update = () => {
      const [d, c] = Array.from(inputs, field => field.valueAsNumber);
      database.value = d + " ms";
      cache.value = c + " ms";
      serial.value = (d + c) + " ms";
      parallel.value = Math.max(d, c) + " ms";
      chart.querySelector("[role=status]").textContent = Math.min(d, c) + " ms";
      chart.style.setProperty("--database", d / (d + c) * 100 + "%");
    };
    chart.addEventListener("input", update);
    chart.querySelector(".cf-delays").hidden = false;
    update();
  });
})();
