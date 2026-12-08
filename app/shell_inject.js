/* 注入 JS：给页面补一块"带洞的底板"。
   外壳把 html/body/#lb/.lbbody/.lbmain/#mpvbox/#mpvview 的背景全部让空了，
   这个底板（第 99 层，在 #grid 之上、#lb 之下）负责把灯箱外面那圈底色重新铺满，
   只在视频容器的矩形处留一个洞 —— 洞的位置一路透下去就是 10bit 视频窗。

   两个必须每帧同步的状态：
     - 灯箱开着（#lb.show）时底板才显示，否则会盖住主界面的网格；
     - 灯箱开着时把 #grid 设成 visibility:hidden —— 它高 40 多万像素、7000 多张图，
       不藏起来的话它就是洞下面最近的一层，洞里看到的会是缩略图而不是视频。
       （用 visibility 而不是 display，是为了不动布局、关闭灯箱后滚动位置不丢。）

   洞用 clip-path 的 evenodd 双路径实现（外框 + 内框=洞），每帧跟随容器实际位置，
   所以窗口缩放、全屏切换、侧栏开合都不用单独处理。 */
(function () {
  if (window.__pwhole) return;
  window.__pwhole = 1;

  var back = document.getElementById('__pwback');
  if (!back) {
    back = document.createElement('div');
    back.id = '__pwback';
    (document.body || document.documentElement).appendChild(back);
  }

  // 灯箱打开时，主界面的这些东西（左侧文件夹树、顶栏、网格、底部条…）本来会被
  // 不透明的 #lb 完全遮住；现在 #lb 背景让空了，它们就会从洞里透上来盖住视频。
  // 所以按"除 #lb / toast / 遮罩 / 脚本以外全部 visibility:hidden"统一收掉，
  // 用 visibility 是为了不动布局（关闭灯箱后滚动位置、面板开合状态都不变）。
  var hidden = [];
  function setMainHidden(on) {
    if (!on) {
      for (var i = 0; i < hidden.length; i++) hidden[i].el.style.visibility = hidden[i].v;
      hidden = [];
      return;
    }
    var kids = document.body.children;
    for (var j = 0; j < kids.length; j++) {
      var e = kids[j];
      if (e === back || e.nodeName === 'SCRIPT') continue;
      if (e.id === 'lb' || e.id === 'toast' || e.id === '__sbwProbe') continue;
      if (e.className && /mask/i.test('' + e.className)) continue;
      if (e.style.visibility === 'hidden') continue;
      hidden.push({ el: e, v: e.style.visibility });
      e.style.visibility = 'hidden';
    }
  }
  var mainHidden = false;

  // 保险：万一哪天灯箱状态和实际不同步（比如页面抛异常），一条命令就能把主界面放回来，
  // 不至于又出现"图片浏览全没了"的假象。Esc 键本身也能关灯箱，这是双保险。
  window.__pwPanic = function () {
    mainHidden = false;
    lastOn = null; lastClip = '';
    setMainHidden(false);
    if (back) back.className = '';
    var lb = document.getElementById('lb');
    if (lb) lb.classList.remove('show');
    document.documentElement.classList.remove('pw-lb');
    return 'restored';
  };

  function tick() {
    try { sync(); } catch (e) { }
    try { watchViewport(); } catch (e) { }
    requestAnimationFrame(tick);
  }

  /* 视口尺寸兜底：外壳是拖着自己搬窗口的，连续 SetWindowPos 时 WebView2 有时
     不派发 window resize，页面就停在旧列数/旧列宽上 —— 表现是卡片宽窄不一、
     标签压到卡片外面。这里自己盯着 innerWidth/innerHeight，一变就补一次 events，
     让页面自带的 debounce 重排（160ms）跑起来。 */
  var lastW = -1, lastH = -1, rzT = 0;
  function watchViewport() {
    var w = window.innerWidth, h = window.innerHeight;
    if (w === lastW && h === lastH) return;
    lastW = w; lastH = h;
    clearTimeout(rzT);
    rzT = setTimeout(function () {
      try { window.dispatchEvent(new Event('resize')); } catch (e) { }
    }, 200);
  }

  /* 每帧都读矩形（灯箱位置会跟手变），但只在值真的变化时才写 DOM。
     7000 多张卡的页面里，每帧 classList.toggle / 写 clipPath 都会触发整页样式失效。 */
  var lastOn = null, lastClip = '';

  function setClip(d) {
    if (d === lastClip) return;
    lastClip = d;
    back.style.clipPath = d;
    back.style.webkitClipPath = d;
  }

  function sync() {
    var lb = document.getElementById('lb');
    var on = !!(lb && lb.classList.contains('show'));

    // 只有灯箱态才让整页透明（给视频开洞）；平时必须保住 --bg 底色，
    // 否则 .card .cap、grid 空白处会直接透出外壳主窗的黑，看着像一块块黑底。
    // 状态翻转时同步一次即可：灯箱被页面自己关掉（Esc/点遮罩）时也会马上撤掉透明态。
    if (on !== lastOn) { document.documentElement.classList.toggle('pw-lb', on); lastOn = on; }

    // 灯箱开关是唯一的"大状态"：切换时收掉/放回整个主界面
    if (on !== mainHidden) {
      mainHidden = on;
      setMainHidden(on);
    }

    // 灯箱关着：底板收起
    if (!on) {
      if (back.className) back.className = '';
      return;
    }
    if (back.className !== 'on') back.className = 'on';

    /* 只有视频态才开洞。图片/网格态绝不开：视频层是画在主窗交换链上的原生内容，
       它不会因为页面切到图片就自己清掉，洞一留着，上一段视频就会从洞里透出来
       盖在图片上（用户反复看到的"浏览图片时背后藏着视频"）。 */
    var main = document.getElementById('lbmain');
    var vidMode = !!(main && main.classList.contains('vidmode'));
    var wrap = document.getElementById('mpvwrap');
    var wrapOn = !!(wrap && getComputedStyle(wrap).display !== 'none');
    if (!vidMode || !wrapOn) {
      setClip('none');
      return;
    }

    var view = document.getElementById('mpvview');
    if (!view) { setClip('none'); return; }
    var r = view.getBoundingClientRect();
    var W = window.innerWidth, H = window.innerHeight;
    if (r.width < 4 || r.height < 4) { setClip('none'); return; }
    var x1 = Math.max(0, r.left), y1 = Math.max(0, r.top);
    var x2 = Math.min(W, r.right), y2 = Math.min(H, r.bottom);
    if (x2 - x1 < 4 || y2 - y1 < 4) { setClip('none'); return; }
    var d = 'path(evenodd, "M0 0 H' + W + ' V' + H + ' H0 Z ' +
            'M' + x1 + ' ' + y1 + ' H' + x2 + ' V' + y2 + ' H' + x1 + ' Z")';
    setClip(d);
  }

  requestAnimationFrame(tick);

  /* 滚轮兜底：正常一格由外壳透传 120 的 delta，浏览器自己就是平滑滚动。
     这里只拦"异常巨大的 step"（历史上出过一格 deltaY=12000 的 bug，滚一下跳一整屏），
     把它压成 160px 再走原生 smooth；触控板的小 delta 完全不动。 */
  function clampWheel(e) {
    if (e.ctrlKey) return;                              /* 缩放组合键不碰 */
    var t = e.target;
    if (t && t.closest && t.closest('#lb')) return;      /* 灯箱内部自己管滚动 */
    if (e.deltaMode !== 0 || Math.abs(e.deltaY) < 600) return;
    e.preventDefault();
    var step = Math.max(120, Math.min(480, Math.abs(e.deltaY) / 75));
    var max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    var to = Math.max(0, Math.min(max, window.scrollY + (e.deltaY > 0 ? step : -step)));
    window.scrollTo({ top: to, behavior: 'smooth' });
  }
  window.addEventListener('wheel', clampWheel, { passive: false, capture: true });
})();
