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
    let frames = success;
    let timer;
    const show = index => {
      const [states, phase, caption] = frames[index];
      slider.value = index;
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
