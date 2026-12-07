# -*- coding: utf-8 -*-
"""v27 回归：顶部文件夹行移除 + 沉浸模式深色控制栏。浏览器 headless 即可验证。"""
import os
import sys
import re
import json
import threading
from datetime import datetime
from http.server import ThreadingHTTPServer

import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
APP = os.path.join(REPO, "app")
# 数据目录：默认用本机安装实例，可用环境变量覆盖（脚本只读 tags.db 与缩略图缓存）
DATA = os.environ.get("PHOTOWALL_HOME", "C:/Users/Jeff/Code/_run/PhotoWall")
os.environ["PHOTOWALL_DATA_DIR"] = DATA
sys.path.insert(0, APP)
_deps = os.path.join(REPO, ".deps")
if os.path.isdir(_deps):
    sys.path.insert(0, _deps)

import tag_server as core  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = 9703
RUN = os.path.join(HERE, "runs", "v27_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
os.makedirs(RUN, exist_ok=True)
R = {"ok": False, "checks": {}, "errors": {}}

core.DB = os.path.join(DATA, "tags.db")
core.THUMBS = os.path.join(DATA, "thumbs")
core.HTML = os.path.join(APP, "tag_gallery.html")
core.init_db()
core.load_libs()
print("[v27] files=%d" % core.scan_lib(), flush=True)
srv = ThreadingHTTPServer(("127.0.0.1", PORT), core.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="msedge")
    page = b.new_page(viewport={"width": 1440, "height": 900})
    page.on("pageerror", lambda e: R["errors"].setdefault("pageerror", []).append(str(e)))
    page.on("console", lambda m: R["errors"].setdefault("console", []).append(m.text) if m.type == "error" else None)
    page.goto("http://127.0.0.1:%d/?scope=photos" % PORT, wait_until="domcontentloaded")
    page.wait_for_function("() => typeof DATA !== 'undefined' && DATA.length > 100", timeout=120000)
    page.wait_for_timeout(1200)

    R["checks"]["no_top_folder_row"] = page.evaluate("() => !document.getElementById('catChips')")
    R["checks"]["tag_row_kept"] = page.evaluate("() => !!document.getElementById('tagChips')")
    hidden_ui = page.evaluate("""() => ({
      btn: !!document.getElementById('btnShowHidden'),
      info: !!document.getElementById('infoShowHidden'),
      setting: !!document.getElementById('setShowHidden'),
      before: !!settings.showHidden
    })""")
    R["hidden_ui"] = hidden_ui
    R["checks"]["no_showhidden_button"] = not hidden_ui["btn"]
    R["checks"]["no_infopop_toggle"] = not hidden_ui["info"]
    R["checks"]["settings_toggle_kept"] = hidden_ui["setting"]
    R["checks"]["settings_toggle_works"] = page.evaluate("""() => {
      const before=!!settings.showHidden;
      document.getElementById('setShowHidden').click();
      const after=!!settings.showHidden;
      document.getElementById('setShowHidden').click();
      return before!==after && !!settings.showHidden===before;
    }""")
    page.screenshot(path=os.path.join(RUN, "top_no_folder_row.png"), clip={"x": 0, "y": 0, "width": 1440, "height": 150})
    page.screenshot(path=os.path.join(RUN, "top_no_scope_switch.png"), clip={"x": 1000, "y": 0, "width": 440, "height": 70})

    entries = page.evaluate("""() => ({
      folderBtn: !!document.getElementById('btnFolder'),
      closeBtn: !!document.getElementById('btnCloseTree'),
      brandBtn: !!document.getElementById('btnBrand'),
      pinleft: document.body.classList.contains('pinleft'),
      shown: document.getElementById('panelL').classList.contains('show'),
      hiddenTagInput: !!document.getElementById('setHiddenTag'),
      hiddenTagNote: document.getElementById('hiddenTagName') ? document.getElementById('hiddenTagName').textContent : '',
      scopeBtns: !!document.getElementById('btnAssets') || !!document.getElementById('btnPhotos'),
      scope: scope,
      scopeInfo: document.getElementById('scopeInfo').textContent,
      dataN: DATA.length
    })""")
    R["entries"] = entries
    R["checks"]["no_top_browse_btn"] = not entries["folderBtn"]
    R["checks"]["no_tree_close_btn"] = not entries["closeBtn"]
    R["checks"]["brand_btn_kept"] = entries["brandBtn"]
    R["checks"]["tree_panel_always_on"] = entries["pinleft"] and entries["shown"]
    R["checks"]["no_hidden_tag_input"] = not entries["hiddenTagInput"]
    R["checks"]["hidden_tag_note"] = "隐藏" in entries["hiddenTagNote"]
    R["checks"]["no_scope_switch"] = (not entries["scopeBtns"] and entries["scope"] == "all"
        and "全部文件夹" in entries["scopeInfo"] and entries["dataN"] > 6000)

    # 顶栏整理：搜索框紧挨「筛选」左侧；同步/导入导出移进设置抽屉
    layout_ui = page.evaluate("""() => {
      const q=document.getElementById('q'), fb=document.getElementById('btnFilter');
      const ids=['btnSync','btnLrSync','btnExport','btnImport','fileImport','syncbox','lrbbox'];
      const panel=document.getElementById('panel');
      const qa=q.getBoundingClientRect(), fa=fb.getBoundingClientRect();
      return {qParent:q.parentElement.className, toolbar:!!document.querySelector('.toolbar'),
              qLeftOfFilter:qa.right<=fa.left+1 && Math.abs((qa.top+qa.height/2)-(fa.top+fa.height/2))<=8,
              inPanel:ids.every(id=>!!panel.querySelector('#'+id)),
              inHeader:ids.filter(id=>!!document.querySelector('.app-header #'+id))};
    }""")
    R["layout_ui"] = layout_ui
    R["checks"]["search_left_of_filter"] = (layout_ui["qParent"] == "actions"
        and not layout_ui["toolbar"] and layout_ui["qLeftOfFilter"])
    R["checks"]["sync_export_in_settings"] = (layout_ui["inPanel"] and not layout_ui["inHeader"])
    page.set_viewport_size({"width": 820, "height": 900})
    page.wait_for_timeout(150)
    narrow = page.evaluate("""() => {
      const ids=['btnBrand','q','btnFilter','btnSort','btnInfo','btnLayout','btnSettings'];
      const ys=ids.map(id=>{const r=document.getElementById(id).getBoundingClientRect();return r.top+r.height/2});
      const q=document.getElementById('q').getBoundingClientRect();
      return {spread:Math.max(...ys)-Math.min(...ys), qw:Math.round(q.width),
              overflow:document.getElementById('head').scrollWidth>document.getElementById('head').clientWidth};
    }""")
    R["narrow"] = narrow
    R["checks"]["one_row_narrow"] = narrow["spread"] <= 8 and not narrow["overflow"]
    page.screenshot(path=os.path.join(RUN, "top_one_row_narrow.png"), clip={"x": 0, "y": 0, "width": 820, "height": 110})
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_timeout(150)
    geom_before = page.evaluate("""() => ({cw:document.documentElement.clientWidth,
      bw:document.body.getBoundingClientRect().width,
      card:(document.querySelector('.card')||{getBoundingClientRect:()=>({width:0})}).getBoundingClientRect().width})""")
    page.evaluate("() => document.getElementById('btnSettings').click()")
    page.wait_for_timeout(280)
    geom_after = page.evaluate("""() => ({cw:document.documentElement.clientWidth,
      bw:document.body.getBoundingClientRect().width,
      card:(document.querySelector('.card')||{getBoundingClientRect:()=>({width:0})}).getBoundingClientRect().width})""")
    R["settings_geom"] = {"before": geom_before, "after": geom_after}
    R["checks"]["settings_no_layout_shift"] = (abs(geom_before["cw"]-geom_after["cw"]) <= 1
        and abs(geom_before["bw"]-geom_after["bw"]) <= 1 and abs(geom_before["card"]-geom_after["card"]) <= 1
        and page.evaluate("() => getComputedStyle(document.documentElement).scrollbarGutter") == "stable"
        and page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--sbw').trim()") != ""
        and page.evaluate("() => getComputedStyle(document.querySelector('#lb .side')).width") == "300px")
    R["checks"]["settings_sync_visible"] = page.evaluate("""() => {
      const b=document.getElementById('btnSync'), r=b.getBoundingClientRect(), p=document.getElementById('panel').getBoundingClientRect();
      return r.width>0 && r.top>=p.top && r.bottom<=p.bottom && r.right<=p.right;
    }""")
    # 全软件统一细滚动条：白底容器（设置/左抽屉/弹层/胶囊浮层）轨道色 = var(--card)，
    # 与容器背景同色才不会显出宽灰槽、衬得滑块很细；主页本身轨道=var(--bg)，与其背景同色。
    sb = page.evaluate("""() => {
      const selectors=['.panel::-webkit-scrollbar-track','.panelL::-webkit-scrollbar-track',
        '.pop::-webkit-scrollbar-track','.tagquick::-webkit-scrollbar-track'];
      const found={};
      for(const ss of document.styleSheets){let rules;try{rules=ss.cssRules}catch(e){continue}
        for(const r of rules){if(r.selectorText && selectors.some(s=>r.selectorText.includes(s)))
          found[r.selectorText]=(r.style.background||r.style.backgroundColor)}}
      const host=(sel)=>{const el=document.querySelector(sel.replace('::-webkit-scrollbar-track',''));
        return el?getComputedStyle(el).backgroundColor:null};
      return {rules:found, panelBg:host('.panel'), panelLBg:host('.panelL'),
              popBg:host('.pop'), tagquickBg:host('.tagquick'),
              globalThumb:getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()};
    }""")
    R["settings_scrollbar"] = sb
    sel_all = " ".join(sb["rules"].keys())
    R["checks"]["settings_scrollbar_like_home"] = (
        all(s in sel_all for s in ('.panel::-webkit-scrollbar-track', '.panelL::-webkit-scrollbar-track',
                                   '.pop::-webkit-scrollbar-track', '.tagquick::-webkit-scrollbar-track'))
        and all("var(--card)" in (v or "") for v in sb["rules"].values())
        and all(bg in ("rgb(255, 255, 255)", "") for bg in
                (sb["panelBg"], sb["panelLBg"], sb["popBg"], sb["tagquickBg"])))
    page.screenshot(path=os.path.join(RUN, "settings_sync_export.png"), clip={"x": 1080, "y": 0, "width": 360, "height": 900})
    page.evaluate("() => document.getElementById('btnCloseSettings').click()")
    page.wait_for_timeout(280)

    # 星级：单选下拉改多选复选框
    page.evaluate("() => document.getElementById('btnFilter').click()")
    page.wait_for_timeout(120)
    # 筛选条：去掉底下那条蓝色底/阴影，左边缘与下一行「标签」文字对齐
    bar_ui = page.evaluate("""() => {
      const f=document.getElementById('filters'), row=document.querySelector('.row-label');
      const cs=getComputedStyle(f);
      return {bg:cs.backgroundColor, shadow:cs.boxShadow, pad:cs.padding,
              dx:f.querySelector('.fitem').getBoundingClientRect().left-row.getBoundingClientRect().left};
    }""")
    R["filter_bar_ui"] = bar_ui
    R["checks"]["filter_bar_flat_and_aligned"] = (bar_ui["bg"] in ("rgba(0, 0, 0, 0)", "transparent")
        and bar_ui["shadow"] == "none" and bar_ui["pad"] == "0px" and abs(bar_ui["dx"]) <= 1)

    # 网格上方的“显示 x / y 张”和浮动分组名都不再占视觉位置
    top_txt = page.evaluate("""() => {
      const c=document.getElementById('count'), d=document.getElementById('dateFloat');
      return {bar:getComputedStyle(c.parentElement).display,
              float:getComputedStyle(d).display, floatOn:d.classList.contains('show')};
    }""")
    R["top_status_text"] = top_txt
    R["checks"]["top_status_text_hidden"] = (top_txt["bar"] == "none" and top_txt["float"] == "none")
    page.screenshot(path=os.path.join(RUN, "top_status_hidden.png"), clip={"x": 0, "y": 0, "width": 900, "height": 150})

    # 吸顶头不能伸进经典滚动条的槽位，否则底部会出现一条横向滚动条
    layout_guard = page.evaluate("""() => {
      const h=document.querySelector('.app-header').getBoundingClientRect(), de=document.documentElement;
      return {headerRight:Math.round(h.right*10)/10, scrollportRight:de.offsetWidth,
              overflow:Math.round((h.right-de.offsetWidth)*10)/10,
              scrollWidth:de.scrollWidth, clientWidth:de.clientWidth};
    }""")
    R["layout_guard"] = layout_guard
    R["checks"]["header_within_scrollport"] = layout_guard["overflow"] <= 0.5

    # 即使旧设置把日期显示存成“内嵌”，网格里也不许再出现占格子的分组标签
    inline_labels = page.evaluate("""() => {
      const old=view.dateMode;
      view.dateMode='inline'; render();
      const n=document.querySelectorAll('#grid .daylab').length;
      view.dateMode=old; render();
      return n;
    }""")
    R["inline_labels"] = inline_labels
    R["checks"]["no_inline_group_labels"] = inline_labels == 0

    # 左栏到网格、网格到窗口右缘的边必须一致（滚动条槽位已由 --sbw 扣掉）
    margins = page.evaluate("""() => {
      const g=document.getElementById('grid').getBoundingClientRect();
      const p=document.getElementById('panelL').getBoundingClientRect();
      const probe=document.getElementById('__sbwProbe');
      return {left:g.left-p.right, right:innerWidth-g.right,
              padR:getComputedStyle(document.body).paddingRight,
              sbw:getComputedStyle(document.documentElement).getPropertyValue('--sbw').trim(),
              probeGap:probe?Math.round(innerWidth-probe.getBoundingClientRect().right):null};
    }""")
    R["margins"] = margins
    R["checks"]["side_margins_symmetric"] = (abs(margins["left"]-margins["right"]) <= 1
        and 14 <= margins["right"] <= 18 and margins["probeGap"] == int(margins["sbw"].replace("px", "") or 0))
    # 网格末列必须铺到右缘：列宽取整曾让最右卡片与网格右缘差 8px，视觉上右边比左边宽
    fill = page.evaluate("""() => {
      const g=document.getElementById('grid'), gr=g.getBoundingClientRect();
      const cards=[...g.querySelectorAll('.card')];
      const maxR=Math.max(...cards.map(c=>c.getBoundingClientRect().right));
      return {gap:Math.round((gr.right-maxR)*10)/10, gridRight:gr.right, cardRight:maxR};
    }""")
    R["grid_fill"] = fill
    R["checks"]["grid_fills_right_edge"] = abs(fill["gap"]) <= 2
    # 最右列不能被右侧遮罩或大阴影硬切：曾有一条 16px 宽的 #edgeMask 盖住末列右缘，
    # 悬停的 24px 大阴影也被同一层裁成一条竖带（2026-12-07 用户截图）
    rc = page.evaluate("""() => {
      const g=document.getElementById('grid'), cards=[...g.querySelectorAll('.card')];
      const maxR=Math.max(...cards.map(c=>c.getBoundingClientRect().right));
      const c=cards.find(c=>Math.abs(c.getBoundingClientRect().right-maxR)<0.6), r=c.getBoundingClientRect();
      return {mask:!!document.getElementById('edgeMask'), gap:document.documentElement.clientWidth-maxR,
              cx:r.x+r.width/2, cy:r.y+r.height/2};
    }""")
    page.mouse.move(rc["cx"], rc["cy"]); page.wait_for_timeout(320)
    hs = page.evaluate("""() => {
      const g=document.getElementById('grid'), cards=[...g.querySelectorAll('.card')];
      const maxR=Math.max(...cards.map(c=>c.getBoundingClientRect().right));
      const c=cards.find(c=>Math.abs(c.getBoundingClientRect().right-maxR)<0.6);
      return getComputedStyle(c.querySelector('.ph')).boxShadow;
    }""")
    page.mouse.move(2, 2); page.wait_for_timeout(120)
    R["right_edge"] = {"mask": rc["mask"], "gap": round(rc["gap"], 1), "hoverShadow": hs}
    R["checks"]["right_edge_not_cut"] = (not rc["mask"] and rc["gap"] >= 4 and "24px" not in hs)

    # 筛选下拉改成自定义胶囊弹层：不再弹浏览器原生菜单，左对齐 + 过渡动画
    sel0 = page.evaluate("""() => {
      const s=document.getElementById('fSize');
      return {nativeVisible:getComputedStyle(s).display!=='none'};
    }""")
    page.locator("#fSizeBtn").click()
    page.wait_for_timeout(220)
    selpop = page.evaluate("""() => {
      const p=document.getElementById('fSizePop'),b=document.getElementById('fSizeBtn');
      const pr=p.getBoundingClientRect(),br=b.getBoundingClientRect();
      return {shown:p.classList.contains('show'), opts:[...p.querySelectorAll('.opt')].map(o=>o.textContent),
              dx:pr.left-br.left, anim:getComputedStyle(p).animationName, below:pr.top>=br.bottom-2,
              w:pr.width, pad:getComputedStyle(p).padding};
    }""")
    page.locator("#fSizePop .opt[data-v='sm']").click()
    page.wait_for_timeout(220)
    sel1 = page.evaluate("""() => ({value:document.getElementById('fSize').value,
      text:document.getElementById('fSizeText').textContent,
      popOpen:document.getElementById('fSizePop').classList.contains('show')})""")
    R["custom_select"] = {"native": sel0, "pop": selpop, "after": sel1}
    R["checks"]["filter_dropdown_custom"] = (not sel0["nativeVisible"] and selpop["shown"]
        and len(selpop["opts"]) == 5 and abs(selpop["dx"]) <= 1 and selpop["anim"] == "popIn"
        and selpop["below"] and sel1["value"] == "sm" and sel1["text"] == "<1MB"
        and not sel1["popOpen"])
    R["checks"]["selpop_tight"] = (selpop["w"] <= 80 and selpop["pad"] == "5px")
    # 格式弹层选项更短（JPEG/WEBP），应比大小弹层还窄；用户截图的右侧空白必须消失。
    page.locator("#fExtBtn").click()
    page.wait_for_timeout(220)
    extpop = page.evaluate("""() => {
      const p=document.getElementById('fExtPop'),b=document.getElementById('fExtBtn');
      const pr=p.getBoundingClientRect(),br=b.getBoundingClientRect();
      return {shown:p.classList.contains('show'), w:pr.width, dx:pr.left-br.left,
              pad:getComputedStyle(p).padding};
    }""")
    R["checks"]["extpop_tight"] = (extpop["shown"] and extpop["w"] <= 70
        and extpop["pad"] == "5px" and abs(extpop["dx"]) <= 1)
    page.locator("#fExtBtn").click()
    page.wait_for_timeout(120)
    page.evaluate("() => {document.getElementById('fSize').value='';syncSelLabels();render()}")

    rate0 = page.evaluate("""() => ({
      oldSelect: !!document.getElementById('fRating'),
      boxes: document.querySelectorAll('#fRatingPop [data-rate]').length,
      checked: document.querySelectorAll('#fRatingPop [data-rate]:checked').length,
      text: document.getElementById('fRatingText').textContent,
      popOpen: document.getElementById('fRatingPop').classList.contains('show')
    })""")
    page.locator("#fRatingBtn").click()
    page.wait_for_timeout(150)
    rate_open = page.evaluate("""() => ({
      pop: document.getElementById('fRatingPop').classList.contains('show'),
      btnOn: document.getElementById('fRatingBtn').classList.contains('on'),
      top: document.getElementById('fRatingPop').getBoundingClientRect().top,
      left: document.getElementById('fRatingPop').getBoundingClientRect().left,
      btnLeft: document.getElementById('fRatingBtn').getBoundingClientRect().left,
      anim: getComputedStyle(document.getElementById('fRatingPop')).animationName,
      width: document.getElementById('fRatingPop').offsetWidth,
      starTexts: [...document.querySelectorAll('#fRatingPop .rate-opt span:not(.rate-stars):not(.rate-none)')].map(e=>e.textContent),
      svgStars: [...document.querySelectorAll('#fRatingPop .rate-stars')].map(e=>e.querySelectorAll('svg').length),
      linkStyle: (() => {const s=getComputedStyle(document.getElementById('rateAll'));
        return {fs:s.fontSize,color:s.color,op:s.opacity}})(),
      sizes: (() => {
        const st=document.querySelector('#fRatingPop .rate-stars'),
              no=document.querySelector('#fRatingPop .rate-none');
        const ss=getComputedStyle(st), ns=getComputedStyle(no);
        const sr=st.getBoundingClientRect(), nr=no.getBoundingClientRect();
        return {starFs:ss.fontSize,noneFs:ns.fontSize,starH:sr.height,noneH:nr.height,
                starLh:ss.lineHeight,noneLh:ns.lineHeight,
                starSvgW:st.querySelector('svg').getBoundingClientRect().width,
                boxW:document.querySelector('#fRatingPop input').getBoundingClientRect().width};
      })(),
      filterShape: (() => {
        const b=document.getElementById('fRatingBtn'), s=document.getElementById('fSize');
        const ids=['fRatingBtn','fSizeBtn','fExtBtn','fNoteBtn'];
        const ws=ids.map(id=>document.getElementById(id).getBoundingClientRect().width);
        const items=[...document.querySelectorAll('#filters .fitem')], vb=document.getElementById('fSizeBtn');
        return {btnRadius:getComputedStyle(b).borderRadius, selRadius:getComputedStyle(s).borderRadius,
                btnW:b.getBoundingClientRect().width, btnMin:getComputedStyle(b).minWidth,
                allW:ws, spread:Math.max(...ws)-Math.min(...ws), pad:getComputedStyle(b).padding,
                btnBorder:getComputedStyle(vb).borderTopWidth, btnBg:getComputedStyle(vb).backgroundColor,
                valOpacity:getComputedStyle(vb).opacity,
                keys:[...document.querySelectorAll('#filters .fk')].map(e=>e.textContent),
                keyFs:getComputedStyle(document.querySelector('#filters .fk')).fontSize,
                oneLine:new Set(items.map(e=>Math.round(e.getBoundingClientRect().top))).size,
                rowH:document.getElementById('filters').getBoundingClientRect().height};
      })(),
      head: !!document.querySelector('#fRatingPop .rate-head'),
      foot: !!document.querySelector('#fRatingPop .rate-foot'),
      lastRow: !!document.querySelector('#fRatingPop .rate-last'),
      inline: (() => {
        const p=document.querySelector('#fRatingPop'), f=document.querySelector('#fRatingPop .rate-foot'),
              a=document.querySelector('#fRatingPop .rate-acts'),
              l=document.querySelector('#fRatingPop [data-rate="0"]');
        if(!p||!f||!l) return null;
        const pr=p.getBoundingClientRect(), fr=f.getBoundingClientRect(), lr=l.getBoundingClientRect();
        return {below:fr.top>=lr.bottom-1, rightAligned:Math.abs((pr.right-8)-fr.right)<=4,
                noActs:!a};
      })()
    })""")
    page.screenshot(path=os.path.join(RUN, "rating_multiselect.png"), clip={"x": 0, "y": 0, "width": 1440, "height": 420})
    # 故障注入：当前库恰好全是 5★/未评分，临时把一张改成 1★ 才能验证筛选确实生效
    page.evaluate("""() => {window.__rx=shown[0];window.__rr=window.__rx.rating;
                            window.__rx.rating=1;render()}""")
    for n in (1, 2, 3, 4):
        page.locator('#fRatingPop input[data-rate="%d"]' % n).uncheck()
    page.wait_for_timeout(150)
    rate_pick = page.evaluate("""() => ({
      text: document.getElementById('fRatingText').textContent,
      sel: [...RATE_SEL].sort((a,b)=>a-b),
      total: shown.length,
      bad: shown.filter(x => ![0,5].includes(Math.min(5,+x.rating||0))).length,
      expect: DATA.filter(x => [0,5].includes(Math.min(5,+x.rating||0)) && (settings.showHidden || !isHidden(x))).length
    })""")
    page.evaluate("""() => {window.__rx.rating=window.__rr;render();window.__rx=null;window.__rr=null}""")
    page.locator("#rateAll").click()
    page.wait_for_timeout(150)
    rate_all = page.evaluate("""() => ({text:document.getElementById('fRatingText').textContent,
      sel:RATE_SEL.size, total:shown.length})""")
    page.locator("#rateNone").click()
    page.wait_for_timeout(150)
    rate_none = page.evaluate("""() => ({text:document.getElementById('fRatingText').textContent,
      sel:RATE_SEL.size, total:shown.length})""")
    page.locator("#rateAll").click()
    page.evaluate("() => document.getElementById('fReset').click()")
    page.wait_for_timeout(150)
    rate_reset = page.evaluate("""() => ({text:document.getElementById('fRatingText').textContent,
      sel:RATE_SEL.size, total:shown.length})""")
    page.evaluate("() => document.getElementById('btnFilter').click()")
    R["rating"] = dict(initial=rate0, opened=rate_open, picked=rate_pick,
                       all=rate_all, none=rate_none, reset=rate_reset)
    R["checks"]["rating_checkbox_ui"] = (not rate0["oldSelect"] and rate0["boxes"] == 6
        and rate0["checked"] == 6 and rate0["text"] == "全部" and not rate0["popOpen"])
    R["checks"]["rating_pop_opens"] = (rate_open["pop"] and rate_open["btnOn"] and rate_open["left"] >= 0
        and abs(rate_open["left"] - rate_open["btnLeft"]) <= 1 and rate_open["anim"] == "popIn"
        and 110 <= rate_open["width"] <= 150 and rate_open["starTexts"] == []
        and rate_open["svgStars"] == [5,4,3,2,1]
        and rate_open["sizes"]["noneFs"] == "12px" and rate_open["sizes"]["starFs"] == "12px"
        and rate_open["sizes"]["starSvgW"] >= 14 and rate_open["sizes"]["boxW"] >= 14
        and not rate_open["head"] and rate_open["foot"] and not rate_open["lastRow"]
        and rate_open["inline"]["below"] and rate_open["inline"]["rightAligned"] and rate_open["inline"]["noActs"]
        and rate_open["linkStyle"]["fs"] == "11px" and float(rate_open["linkStyle"]["op"]) < 1)
    fshape = rate_open["filterShape"]
    # 组合版：一行「键 + 值」，值去掉胶囊边框、未改时半淡，改过由 .on 高亮
    R["checks"]["filter_key_value_style"] = (fshape["btnBorder"] == "0px"
        and fshape["btnBg"] in ("rgba(0, 0, 0, 0)", "transparent")
        and fshape["keyFs"] == "11.5px" and float(fshape["valOpacity"]) < 1
        and fshape["keys"] == ["评分", "大小", "格式", "备注", "无标签"])
    R["checks"]["rating_button_no_extra_gap"] = (fshape["btnMin"] == "0px" and fshape["btnW"] <= 80)
    R["checks"]["filter_row_single_line"] = (fshape["oneLine"] == 1 and fshape["rowH"] <= 30
        and max(fshape["allW"]) <= 70)
    R["checks"]["rating_multi_select"] = (rate_pick["text"] == "5★、未评分" and rate_pick["sel"] == [0, 5]
        and rate_pick["bad"] == 0 and 0 < rate_pick["total"] == rate_pick["expect"] < rate_all["total"])
    R["checks"]["rating_all_none_reset"] = (rate_all["text"] == "全部" and rate_all["sel"] == 6
        and rate_none["text"] == "无" and rate_none["sel"] == 0 and rate_none["total"] == 0
        and rate_reset["text"] == "全部" and rate_reset["sel"] == 6 and rate_reset["total"] == rate_all["total"])
    # 组合版核心：值改过后高亮、只有这时才出现「重置筛选」；重置后两者都复原
    fstate = page.evaluate("""() => {
      const s=document.getElementById('fSize'); s.value='md'; buildSelPop('fSize'); syncFilterState();
      const btn=document.getElementById('fSizeBtn'), rst=document.getElementById('fReset');
      const on={on:btn.classList.contains('on'), reset:getComputedStyle(rst).display!=='none',
                text:document.getElementById('fSizeText').textContent};
      rst.click();
      return {on:on, off:{on:btn.classList.contains('on'),
                reset:getComputedStyle(rst).display!=='none', val:s.value}};
    }""")
    page.wait_for_timeout(120)
    R["filter_state"] = fstate
    R["checks"]["filter_state_highlight"] = (fstate["on"]["on"] and fstate["on"]["reset"]
        and fstate["on"]["text"] == "1–5MB" and not fstate["off"]["on"]
        and not fstate["off"]["reset"] and fstate["off"]["val"] == "")

    brand0 = page.evaluate("""() => ({
      hasRail:!!document.getElementById('treeRail'),
      hasFoldBtn:!!document.getElementById('btnFoldTree'),
      startOff:document.getElementById('btnBrand').classList.contains('off')
    })""")
    page.evaluate("() => document.getElementById('btnBrand').click()")
    page.wait_for_timeout(400)
    hidden = page.evaluate("""() => ({
      notree:document.body.classList.contains('notree'),
      panelRight:document.getElementById('panelL').getBoundingClientRect().right,
      pad:getComputedStyle(document.body).paddingLeft,
      off:document.getElementById('btnBrand').classList.contains('off'),
      tf:getComputedStyle(document.getElementById('panelL')).transform
    })""")
    page.evaluate("() => document.getElementById('btnBrand').click()")
    page.wait_for_timeout(400)
    back = page.evaluate("""() => ({
      notree:document.body.classList.contains('notree'),
      panelRight:document.getElementById('panelL').getBoundingClientRect().right,
      pad:getComputedStyle(document.body).paddingLeft
    })""")
    brand = dict(brand0, hidden=hidden, back=back)
    R["brand"] = brand
    R["checks"]["no_fold_rail"] = not brand["hasRail"] and not brand["hasFoldBtn"]
    R["checks"]["brand_toggles_tree"] = (not brand["startOff"] and brand["hidden"]["notree"]
        and brand["hidden"]["panelRight"] <= 1 and brand["hidden"]["pad"] == "16px"
        and brand["hidden"]["off"] and not brand["back"]["notree"]
        and brand["back"]["panelRight"] > 250 and brand["back"]["pad"] == "314px")

    page.evaluate("() => document.getElementById('btnBrand').click()")
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(RUN, "tree_hidden_by_brand.png"))
    page.evaluate("() => document.getElementById('btnBrand').click()")

    page.evaluate("() => openSettings()")
    page.wait_for_timeout(300)
    page.screenshot(path=os.path.join(RUN, "settings_one_scroll.png"))
    setscroll = page.evaluate("""() => {
      const on=document.documentElement.classList.contains('setopen');
      const ov=getComputedStyle(document.body).overflow;
      closeSettings();
      const off=!document.documentElement.classList.contains('setopen');
      return {on,off,ov};
    }""")
    R["setscroll"] = setscroll
    R["checks"]["settings_single_scroll"] = setscroll["on"] and setscroll["off"] and setscroll["ov"] == "hidden"

    page.evaluate("() => openTree()")
    page.wait_for_timeout(1200)
    tree = page.evaluate("""() => {
      const rows=[...document.querySelectorAll('#tree .tnode')];
      return {n:rows.length, names:rows.slice(0,4).map(r=>r.querySelector('.tn').textContent)};
    }""")
    R["tree"] = tree
    R["checks"]["tree_present"] = tree["n"] > 1
    # 选择圈：未选中必须是空心圆（无加号），深色描边 + 阴影，浅色图上才看得清
    pk = page.evaluate("""() => {
      const b=document.querySelector('.card .pick'); if(!b)return null;
      const cs=getComputedStyle(b), before=b.textContent;
      b.click(); const on={text:b.textContent, bg:getComputedStyle(b).backgroundColor};
      b.click();
      return {before:before, radius:cs.borderRadius, bw:parseFloat(cs.borderTopWidth),
              shadow:cs.boxShadow, w:cs.width, h:cs.height, size:parseFloat(cs.width),
              rectSize:b.getBoundingClientRect().width, on:on};
    }""")
    R["pick_style"] = pk
    R["checks"]["pick_hollow_circle"] = bool(pk) and pk["before"] == "" \
        and pk["radius"] == "50%" and pk["bw"] >= 2 and pk["shadow"] != "none" \
        and pk["on"]["text"] == "✓" and abs(pk["size"] - 22) <= 1
    # 批量操作条：底部悬浮 fixed 条带，选中不推动网格，出现/消失是淡入淡出
    page.wait_for_timeout(320)  # 等上一步的选择清空过渡走完，否则量到的是淡出中间态
    grid_before = page.evaluate("() => document.getElementById('grid').getBoundingClientRect().top")
    idle_bar = page.evaluate("""() => {const cs=getComputedStyle(document.getElementById('batch'));
      return {opacity:parseFloat(cs.opacity), vis:cs.visibility, pos:cs.position,
              wallPad:getComputedStyle(document.querySelector('.wall')).paddingBottom};}""")
    page.evaluate("() => document.querySelector('.card .pick').click()")
    page.wait_for_timeout(340)
    bf = page.evaluate("""(before) => {
      const b=document.getElementById('batch'), cs=getComputedStyle(b), r=b.getBoundingClientRect();
      const add=document.getElementById('batchAdd'), del=document.getElementById('batchDel'), clr=document.getElementById('batchClear');
      const dr=del.getBoundingClientRect(), cr=clr.getBoundingClientRect();
      const pl=document.querySelector('.panelL'), pr=pl?pl.getBoundingClientRect():null;
      const ox=(pr&&pr.left<1&&pr.right>0)?pr.right:0;
      const sbw=parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--sbw'))||0;
      const contentW=document.documentElement.clientWidth-sbw;
      const bc=document.getElementById('batchCount').getBoundingClientRect();
      return {pos:cs.position, bottomGap:Math.round(innerHeight-r.bottom),
        centerOffset:Math.round((r.left+r.width/2)-((ox+contentW)/2)),
        ox:Math.round(ox), leftGap:Math.round(r.left-ox), rightGap:Math.round(contentW-r.right),
        countLeft:Math.round(bc.left-r.left),
        w:Math.round(r.width), h:Math.round(r.height),
        opacity:parseFloat(cs.opacity), vis:cs.visibility, z:parseInt(cs.zIndex),
        radius:cs.borderRadius, shadow:cs.boxShadow, border:cs.borderTopWidth,
        dur:cs.transitionDuration, props:cs.transitionProperty,
        gapAfterGrid:Math.round(innerHeight-r.bottom),
        gridShift:Math.round(document.getElementById('grid').getBoundingClientRect().top-before),
        dangerGap:Math.round(cr.left-dr.right), delBg:getComputedStyle(del).backgroundColor,
        clearBorder:parseFloat(getComputedStyle(clr).borderTopWidth),
        primaryBg:getComputedStyle(add).backgroundColor,
        wallPad:getComputedStyle(document.querySelector('.wall')).paddingBottom,
        wallMargin:parseFloat(getComputedStyle(document.querySelector('.wall')).marginBottom)};
    }""", grid_before)
    page.evaluate("() => document.getElementById('batchClear').click()")
    page.wait_for_timeout(340)
    bar_off = page.evaluate("""() => {const b=document.getElementById('batch'), cs=getComputedStyle(b);
      return {opacity:parseFloat(cs.opacity), vis:cs.visibility,
              wallPad:getComputedStyle(document.querySelector('.wall')).paddingBottom,
              wallMargin:parseFloat(getComputedStyle(document.querySelector('.wall')).marginBottom)};}""")
    R["batch_float"] = {"idle": idle_bar, "on": bf, "off": bar_off}
    R["checks"]["batch_floats_bottom"] = (bf["pos"] == "fixed" and abs(bf["bottomGap"] - 18) <= 3
        and abs(bf["centerOffset"]) <= 3 and bf["opacity"] == 1 and bf["vis"] == "visible"
        and bf["z"] > 30 and bf["radius"] == "10px")
    R["checks"]["batch_clear_of_side_panel"] = (bf["ox"] > 0 and bf["leftGap"] >= 8
        and abs(bf["leftGap"] - bf["rightGap"]) <= 4 and bf["countLeft"] >= 10)
    R["checks"]["batch_no_layout_shift"] = abs(bf["gridShift"]) <= 1
    R["checks"]["batch_reserves_bottom_space"] = (bf["wallMargin"] >= 90
        and bar_off["wallMargin"] == 0 and bf["wallPad"] == "60px")
    R["checks"]["batch_fade_transition"] = ("opacity" in bf["props"]
        and 0.1 <= float(bf["dur"].split(",")[0].strip().rstrip("s")) <= 0.35
        and idle_bar["opacity"] == 0 and idle_bar["vis"] == "hidden"
        and bar_off["opacity"] == 0 and bar_off["vis"] == "hidden")
    # 选择态仍是独立状态条：卡片面 + 阴影，危险操作单独分组，与清空拉开距离
    R["checks"]["batch_state_bar"] = (bf["shadow"] != "none" and bf["border"] == "1px"
        and bf["dangerGap"] >= 10 and bf["delBg"] in ("rgba(0, 0, 0, 0)", "transparent")
        and bf["clearBorder"] == 0 and bf["primaryBg"] == "rgb(0, 103, 192)")
    tree_all = page.evaluate("""() => ({
      tops: (TREE && TREE.children || []).map(x=>x.name),
      nodes: document.querySelectorAll('#tree .tnode').length,
      visible: [...document.querySelectorAll('#tree .tnode')].map(r=>r.dataset.path),
      rootOpen: document.querySelector('#tree .tkids').classList.contains('open')
    })""")
    R["tree_all"] = tree_all
    R["checks"]["tree_all_sources"] = (len(tree_all["tops"]) == 4
        and all(any(p == t for p in tree_all["visible"]) for t in tree_all["tops"])
        and "03_网络素材" in tree_all["tops"] and tree_all["rootOpen"])
    page.screenshot(path=os.path.join(RUN, "all_folders_tree.png"), clip={"x": 0, "y": 0, "width": 330, "height": 700})
    R["count_before"] = page.evaluate("() => shown.length")
    page.evaluate("""() => {
      const walk=n=>{treeOpen.add(n.path);n.children.forEach(walk)};walk(TREE);renderTree(TREE);
      const rows=[...document.querySelectorAll('#tree .tnode')].filter(x=>x.offsetParent!==null);
      const r=rows.find(x=>x.dataset.path && x.dataset.path.indexOf('/')>=0);
      if(r) r.click();
    }""")
    page.wait_for_timeout(350)
    R["after_click"] = page.evaluate("() => ({n:shown.length, f:folderFilter})")
    R["checks"]["tree_filters"] = bool(R["after_click"]["f"]) and R["after_click"]["n"] <= R["count_before"]
    scope_after = page.evaluate("""() => ({text:document.getElementById('scopeInfo').textContent,
      n:shown.length, folder:folderFilter, leaf:folderFilter.split('/').pop()})""")
    R["scope_after"] = scope_after
    page.screenshot(path=os.path.join(RUN, "scope_info_filtered.png"), clip={"x": 280, "y": 0, "width": 1160, "height": 110})
    R["checks"]["scope_info_follows_filter"] = (scope_after["text"].startswith(str(scope_after["n"])+" 张")
        and scope_after["leaf"] in scope_after["text"] and "全部文件夹" not in scope_after["text"])
    # 换界面/换目录时清掉旧选择：选 2 张再跳目录，不能显示成 4 张
    nav_sel = page.evaluate("""() => {
      const pick=document.querySelector('.card .pick'); if(!pick)return null;
      pick.click();
      return {before:selected.size};
    }""")
    page.wait_for_timeout(320)
    nav_jump = page.evaluate("""() => {
      document.getElementById('folderChip').click();
      return {after:selected.size, folder:folderFilter,
              batchShown:document.getElementById('batch').classList.contains('show')};
    }""")
    page.wait_for_timeout(320)
    nav_vis = page.evaluate("() => getComputedStyle(document.getElementById('batch')).visibility")
    R["nav_selection"] = {**nav_sel, **nav_jump, "vis": nav_vis}
    R["checks"]["selection_cleared_on_navigation"] = bool(nav_sel) and nav_sel["before"] > 0 \
        and nav_jump["after"] == 0 and nav_vis == "hidden" \
        and not nav_jump["batchShown"] and nav_jump["folder"] == ""
    selected_shadow = page.evaluate("""() => {
      const el=document.querySelector('#tree .tnode.on');
      if(!el)return null;
      const cs=getComputedStyle(el);
      const px=[...(cs.boxShadow||'').matchAll(/([\\d.]+)px/g)].map(m=>parseFloat(m[1]));
      return {path:el.dataset.path, shadow:cs.boxShadow, bg:cs.backgroundColor,
              maxBlur:px.length?Math.max(...px):0,
              count:document.querySelectorAll('#tree .tnode.on').length};
    }""")
    R["selected_shadow"] = selected_shadow
    R["checks"]["tree_selected_shadow"] = bool(selected_shadow) and selected_shadow["count"] == 1 \
        and selected_shadow["shadow"] not in ("none", "") and "0px 0px 0px 0px" not in selected_shadow["shadow"] \
        and selected_shadow["maxBlur"] <= 6
    page.screenshot(path=os.path.join(RUN, "tree_selected_shadow.png"), clip={"x": 0, "y": 0, "width": 330, "height": 700})
    page.evaluate("""() => { const r=document.querySelector('#tree .tnode'); if(r) r.click(); }""")

    # 评分并入信息区第一行
    page.evaluate("""() => {const x=shown.find(y=>!isVideo(y)); if(x) openLb(x.id)}""")
    page.wait_for_timeout(900)

    # 胶片条缩略图按原图比例：竖图窄、横图宽，内容不被裁切
    film = page.evaluate("""() => {
      const items=[...document.querySelectorAll('#film .fitem')];
      if(!items.length) return {skip:true};
      const measure=el=>{const y=shown[+el.dataset.i], r=el.getBoundingClientRect();
        return {srcAr:(+y.w>0&&+y.h>0)?y.w/y.h:0, itemAr:r.width/r.height, w:r.width,
                fit:getComputedStyle(el.querySelector('img')).objectFit};};
      const tall=items.find(el=>{const y=shown[+el.dataset.i];return y.w>0&&y.h>0&&y.w/y.h<0.9});
      const wide=items.find(el=>{const y=shown[+el.dataset.i];return y.w>0&&y.h>0&&y.w/y.h>1.5});
      return {tall:tall?measure(tall):null, wide:wide?measure(wide):null};
    }""")
    R["filmstrip"] = film
    t = film.get("tall") or {}
    # 过长图被最小宽度 48px 钳住：不追求严格等比，但不能细成一条线
    loose = t.get("srcAr", 1) < 0.83
    ar_ok = (t.get("itemAr", 0) >= t.get("srcAr", 0) - 0.02
        and ((loose and t.get("itemAr", 0) <= t.get("srcAr", 0) + 0.45)
             or (not loose and abs(t.get("itemAr", 0) - t.get("srcAr", 0)) <= 0.12)))
    R["checks"]["filmstrip_keeps_source_ratio"] = (not film.get("skip") and film.get("tall")
        and t["srcAr"] > 0 and t.get("w", 0) >= 46 and ar_ok
        and t["fit"] == "cover"
        and (not film.get("wide") or film["wide"]["w"] > t["w"] + 15))

    # 胶片条只占预览区：不压右侧信息栏；顶边可拖动改高度；左右箭头滚动
    fw = page.evaluate("""() => {
      const w=document.getElementById('filmwrap').getBoundingClientRect();
      const s=document.querySelector('.side').getBoundingClientRect();
      const el=document.getElementById('film'),g=document.getElementById('filmgrip').getBoundingClientRect();
      const item=document.querySelector('#film .fitem');
      return {right:w.right, sideLeft:s.left, h:el.getBoundingClientRect().height,
              gripY:g.top+g.height/2, max:el.scrollWidth-el.clientWidth,
              itemH:item?item.getBoundingClientRect().height:0,
              gripVisual:getComputedStyle(document.getElementById('filmgrip'),'::after').content};
    }""")
    R["filmwrap"] = fw
    R["checks"]["filmstrip_not_over_side"] = fw["right"] <= fw["sideLeft"] + 1
    R["checks"]["filmstrip_grip_hidden"] = fw["gripVisual"] == "none"
    # 信息栏贴窗口右缘和下缘，灯箱铺满视口（不被 scrollbar-gutter 预留槽位吃掉）
    edge = page.evaluate("""() => {
      const lb=document.getElementById('lb').getBoundingClientRect();
      const s=document.querySelector('.side').getBoundingClientRect();
      const de=document.documentElement;
      return {vw:innerWidth, vh:innerHeight, lbRight:lb.right, sideRight:s.right, sideBottom:s.bottom,
              gutter:getComputedStyle(de).scrollbarGutter, bodyRight:document.body.getBoundingClientRect().right,
              docScroll:de.scrollWidth};
    }""")
    R["side_edge"] = edge
    R["checks"]["side_fills_window_edge"] = (abs(edge["lbRight"]-edge["vw"])<=1
        and abs(edge["sideRight"]-edge["vw"])<=1 and abs(edge["sideBottom"]-edge["vh"])<=1)
    # 灯箱打开时不留滚动条槽位，否则信息栏右边会露出一条 10px 主题底色灰带
    R["checks"]["lb_no_scrollbar_gutter"] = (edge["gutter"] == "auto"
        and abs(edge["bodyRight"]-edge["vw"])<=1 and edge["docScroll"]>=edge["vw"])
    page.mouse.move(600, fw["gripY"])
    page.mouse.down()
    page.mouse.move(600, fw["gripY"] - 40, steps=4)
    page.mouse.up()
    page.wait_for_timeout(120)
    fw2 = page.evaluate("""() => {
      const w=document.getElementById('filmwrap').getBoundingClientRect();
      const s=document.querySelector('.side').getBoundingClientRect();
      const item=document.querySelector('#film .fitem');
      return {right:w.right, sideLeft:s.left, h:document.getElementById('film').getBoundingClientRect().height,
              itemH:item?item.getBoundingClientRect().height:0};
    }""")
    R["checks"]["filmstrip_drag_resize"] = (fw2["h"] >= fw["h"] + 30 and fw2["right"] <= fw2["sideLeft"] + 1)
    R["checks"]["filmstrip_thumbs_scale_on_drag"] = (fw["itemH"] > 0 and fw2["itemH"] >= fw["itemH"] + 25)
    arr0 = page.evaluate("""() => {
      const el=document.getElementById('film');el.scrollLeft=0;updateFilmArrows();
      return {lHide:document.getElementById('filmPrev').classList.contains('hide'),
              rHide:document.getElementById('filmNext').classList.contains('hide'), sl:el.scrollLeft};
    }""")
    if not arr0["rHide"]:
        page.locator("#filmNext").click()
        page.wait_for_timeout(600)
    arr1 = page.evaluate("""() => {
      const el=document.getElementById('film');
      return {lHide:document.getElementById('filmPrev').classList.contains('hide'),
              rHide:document.getElementById('filmNext').classList.contains('hide'), sl:el.scrollLeft};
    }""")
    arr2 = page.evaluate("""() => {
      const el=document.getElementById('film');el.scrollLeft=el.scrollWidth;updateFilmArrows();
      return {lHide:document.getElementById('filmPrev').classList.contains('hide'),
              rHide:document.getElementById('filmNext').classList.contains('hide')};
    }""")
    R["film_arrows"] = {"start": arr0, "after": arr1, "end": arr2}
    R["checks"]["filmstrip_arrows_scroll"] = (arr0["lHide"] and not arr0["rHide"]
        and arr1["sl"] > arr0["sl"] + 100 and not arr1["lHide"]
        and arr2["rHide"] and not arr2["lHide"])

    # 顶栏关闭 X 去掉，改成图片名前面的后退箭头（点击回主界面）
    back = page.evaluate("""() => {
      const b=document.getElementById('btnBackLb'), n=document.getElementById('lbname'), c=document.getElementById('lbcats');
      const rb=b?b.getBoundingClientRect():null, rn=n.getBoundingClientRect(), rc=c?c.getBoundingClientRect():null;
      const cy=r=>r.top+r.height/2;
      return {old:!!document.getElementById('btnCloseLb'), has:!!b,
              before:!!rb&&rb.right<=rn.left+1, title:b?b.title:'',
              svg:b?b.querySelectorAll('svg path').length:0,
              dyName:rb&&rn?Math.abs(cy(rb)-cy(rn)):99,
              dyCats:rb&&rc?Math.abs(cy(rb)-cy(rc)):99};
    }""")
    R["back_btn"] = back
    R["checks"]["lb_back_button"] = (not back["old"] and back["has"] and back["before"]
        and "返回" in back["title"] and back["svg"] == 2
        and back["dyName"] <= 1 and back["dyCats"] <= 1)
    page.locator("#btnBackLb").click()
    page.wait_for_timeout(150)
    R["checks"]["lb_back_closes"] = page.evaluate("() => !document.getElementById('lb').classList.contains('show')")
    # 回到网格页要恢复稳定槽位，关闭灯箱时页面不能突然缩放
    R["checks"]["grid_gutter_restored"] = page.evaluate(
        "() => getComputedStyle(document.documentElement).scrollbarGutter === 'stable'")
    page.evaluate("""() => {const x=shown.find(y=>!isVideo(y)); openLb(x.id)}""")
    page.wait_for_timeout(500)

    info = page.evaluate("""() => {
      const box=document.getElementById('exifbox');
      const first=box.firstElementChild;
      return {
        h3:[...document.querySelectorAll('.side h3')].map(h=>h.textContent),
        firstLabel:first ? first.textContent.trim() : '',
        inBox:!!box.querySelector('#starpick'),
        stars:document.querySelectorAll('#starpick span').length,
        svgStars:document.querySelectorAll('#starpick svg').length,
        svgOn:document.querySelectorAll('#starpick svg.on').length,
        rating:(shown[cur].rating||0),
        svgPath:document.querySelector('#starpick svg path').getAttribute('d').length,
        svgW:document.querySelector('#starpick svg').getBoundingClientRect().width,
        exifRows:document.getElementById('exifRows').children.length,
        grid:getComputedStyle(document.getElementById('exifRows')).display,
        labelFs:getComputedStyle(document.querySelector('#exifbox .exifk')).fontSize,
        labelLh:getComputedStyle(document.querySelector('#exifbox .exifk')).lineHeight,
        labelCy:(r=>r.top+r.height/2)(document.querySelector('#exifbox .exifk').getBoundingClientRect()),
        starCy:(r=>r.top+r.height/2)(document.querySelector('#starpick svg').getBoundingClientRect()),
        starLeft:document.querySelector('#starpick svg').getBoundingClientRect().left,
        starCellLeft:document.querySelector('#starpick').getBoundingClientRect().left,
        resLeft:document.querySelector('#exifRows .exifv').getBoundingClientRect().left,
        resText:document.querySelector('#exifRows .exifv').textContent.trim()
      };
    }""")
    page.screenshot(path=os.path.join(RUN, "rating_in_info.png"))
    page.evaluate("() => closeLb()")
    R["info"] = info
    R["checks"]["rating_in_info_first_row"] = (info["h3"].count("评分") == 0
        and info["firstLabel"] == "评分" and info["inBox"] and info["stars"] == 5
        and info["svgStars"] == 5 and info["svgOn"] == info["rating"] and info["svgPath"] > 40
        and info["exifRows"] > 0 and info["grid"] == "contents"
        and info["svgW"] == 16 and info["labelFs"] == "11px"
        and abs(info["labelCy"] - info["starCy"]) <= 2
        and info["resLeft"] - info["starLeft"] == 1)

    # 标签输入框聚焦：常用标签胶囊面板（10 个 + ··· 展开 + 点击打标）
    page.evaluate("""() => {
      window.__tagBak=DATA.slice(0,20).map(x=>[...(x.tags||[])]);
      DATA.slice(0,20).forEach((x,i)=>x.tags=[...(x.tags||[]),'测试常用'+i]);
    }""")
    page.evaluate("() => openLb(shown[0].id)")
    page.wait_for_timeout(500)
    note_before = page.evaluate("() => document.getElementById('noteInput').getBoundingClientRect().top")
    page.evaluate("() => document.getElementById('tagInput').focus()")
    page.wait_for_timeout(120)
    quick0 = page.evaluate("""() => {
      const el=document.getElementById('tagQuick'), inp=document.getElementById('tagInput');
      const chips=[...el.querySelectorAll('.tq')].map(b=>b.textContent);
      const cnt={};DATA.forEach(x=>(x.tags||[]).forEach(t=>{if(t&&t!==hiddenName())cnt[t]=(cnt[t]||0)+1}));
      const r=el.getBoundingClientRect();
      return {shown:getComputedStyle(el).display!=='none', chips:chips, allCount:Object.keys(cnt).length,
              below:r.top>=inp.getBoundingClientRect().bottom-2,
              position:getComputedStyle(el).position,
              noteTop:document.getElementById('noteInput').getBoundingClientRect().top,
              overlapsNote:r.bottom>document.querySelector('#lb .side h3:nth-of-type(2)').getBoundingClientRect().top,
              inSide:!!document.querySelector('#lb .side #tagQuick')};
    }""")
    R["checks"]["tagquick_overlay"] = (quick0["position"] == "absolute"
        and abs(quick0["noteTop"] - note_before) <= 1 and quick0["overlapsNote"])
    R["checks"]["tagquick_focus"] = (quick0["shown"] and quick0["inSide"] and quick0["below"]
        and len(quick0["chips"]) == min(10, quick0["allCount"]) + (1 if quick0["allCount"] > 10 else 0)
        and (quick0["allCount"] <= 10 or quick0["chips"][-1] == "···"))
    page.screenshot(path=os.path.join(RUN, "tagquick_panel.png"), clip={"x": 1120, "y": 0, "width": 320, "height": 760})
    page.evaluate("() => document.querySelector('#tagQuick .tq.more').click()")
    page.wait_for_timeout(100)
    quick1 = page.evaluate("""() => ({n:document.querySelectorAll('#tagQuick .tq').length,
      more:document.querySelector('#tagQuick .tq.more').textContent})""")
    R["checks"]["tagquick_expand"] = quick1["n"] > len(quick0["chips"]) and quick1["more"] == "收起"
    # 用延迟 300ms 的假 /api/tag 响应抓「保存未完成时标签栏已刷新」的旧 bug
    page.evaluate("""() => {
      window.__fetchOrig=window.fetch;
      window.fetch=(u,o)=>String(u).includes('/api/tag')
        ? new Promise(res=>setTimeout(()=>res({ok:true,json:()=>Promise.resolve({ok:true})}),300))
        : window.__fetchOrig(u,o);
    }""")
    quick2a = page.evaluate("""() => {
      const el=document.getElementById('tagQuick');
      const b=[...el.querySelectorAll('.tq:not(.more):not(.applied)')][0];
      const t=b?b.textContent:null;
      window.__qt=t;
      const before=(shown[cur].tags||[]).slice();
      if(b)b.click();
      return {tag:t, before:before, immediate:(shown[cur].tags||[]).slice(),
              immediateBar:document.getElementById('taglist').textContent,
              open:getComputedStyle(el).display!=='none'};
    }""")
    page.wait_for_timeout(500)
    quick2b = page.evaluate("""() => ({
      after:(shown[cur].tags||[]).slice(), bar:document.getElementById('taglist').textContent,
      chipOn:[...document.querySelectorAll('#tagQuick .tq')].some(b=>b.textContent===window.__qt&&b.classList.contains('applied'))
    })""")
    R["tagquick"] = {"initial": quick0, "expanded": quick1, "added": quick2a, "afterSave": quick2b}
    page.screenshot(path=os.path.join(RUN, "tagquick_added.png"), clip={"x": 1120, "y": 0, "width": 320, "height": 520})
    R["checks"]["tagquick_add"] = (bool(quick2a["tag"]) and quick2a["tag"] not in quick2a["before"]
        and quick2a["tag"] not in quick2a["immediate"] and quick2a["tag"] not in quick2a["immediateBar"]
        and quick2a["tag"] in quick2b["after"] and quick2a["tag"] in quick2b["bar"]
        and quick2b["chipOn"] and quick2a["open"])
    page.evaluate("""() => {
      document.getElementById('tagInput').blur(); closeLb();
      DATA.slice(0,20).forEach((x,i)=>x.tags=window.__tagBak[i]);
      window.fetch=window.__fetchOrig;
      delete window.__tagBak; delete window.__fetchOrig; delete window.__qt;
    }""")
    page.wait_for_timeout(120)

    dark = page.evaluate("""() => {
      document.getElementById('lb').classList.add('immersive');
      const bar=document.getElementById('mpvbar');
      const cs=getComputedStyle(bar);
      return {bg:cs.backgroundColor, color:cs.color, border:cs.borderTopColor,
              filter:cs.backdropFilter, seek:getComputedStyle(document.getElementById('mpvseek')).backgroundImage.slice(0,90)};
    }""")
    R["dark"] = dark
    R["checks"]["dark_bar"] = "rgba(14, 14, 16, 0.82)" in dark["bg"]
    R["checks"]["light_icons"] = dark["color"] not in ("rgb(26, 26, 26)", "rgb(0, 0, 0)")

    page.evaluate("""() => {
      document.getElementById('lb').classList.add('show');
      const b=document.getElementById('mpvbox');
      b.style.display='flex'; b.style.width='760px'; b.style.height='470px';
      document.getElementById('mpvbar').style.height='50px';
    }""")
    page.wait_for_timeout(200)
    page.screenshot(path=os.path.join(RUN, "immersive_dark_bar.png"))

    # “更多动效”开关：开=黄黑流动条纹（8px 边框）/ 关=静止蓝灰边框、删除不播动画
    mo = page.evaluate("""async () => {
      const probe=()=>{const c=document.querySelector('.card.sel')||document.querySelector('.card');
        if(!c)return null;
        const ph=c.querySelector('.ph'), im=c.querySelector('img');
        const rp=ph.getBoundingClientRect(), ri=im.getBoundingClientRect(), cs=getComputedStyle(ph,'::before');
        return {gap:Math.round(ri.left-rp.left), bg:cs.backgroundImage.slice(0,60), bgc:cs.backgroundColor,
                anim:cs.animationName,
                frame:getComputedStyle(document.documentElement).getPropertyValue('--selframe').trim()};};
      const t=document.getElementById('setMoreMotion');
      const onCls=document.documentElement.classList.contains('more-motion');
      const c0=document.querySelector('.card'); if(!c0||!t) return {skip:true};
      c0.querySelector('.pick').click(); await new Promise(r=>setTimeout(r,420));
      const onProbe=probe();
      t.checked=false; t.dispatchEvent(new Event('change'));
      await new Promise(r=>setTimeout(r,420));
      const off={cls:document.documentElement.classList.contains('more-motion'), probe:probe()};
      /* 关态删除：不应出现 .deleting，数据立刻减少 */
      const origFetch=window.fetch, origConfirm=window.confirmDelete;
      window.confirmDelete=()=>true;
      window.fetch=async(u,o)=>String(u)==='/api/delete_batch'
        ? {ok:true,json:async()=>({ok:true,deleted:JSON.parse(o.body).paths,failed:[]})}
        : origFetch(u,o);
      const n0=DATA.length;
      document.getElementById('batchDel').click();
      await new Promise(r=>setTimeout(r,220));
      const del={deleting:document.querySelectorAll('.card.deleting').length, data:DATA.length};
      await new Promise(r=>setTimeout(r,2400));     /* 等 refreshAfterDelete 走完再复原 fetch */
      t.checked=true; t.dispatchEvent(new Event('change'));
      await new Promise(r=>setTimeout(r,300));
      window.fetch=origFetch; window.confirmDelete=origConfirm;
      const onBack={cls:document.documentElement.classList.contains('more-motion')};
      return {onCls, onProbe, off, del, n0, onBack};
    }""")
    R["more_motion"] = mo
    R["checks"]["more_motion_on_stripes"] = (not mo.get("skip")
        and mo.get("onCls") is True and mo["onProbe"]["frame"] == "8px"
        and mo["onProbe"]["anim"] == "selStripe" and "242, 196, 12" in mo["onProbe"]["bg"])
    R["checks"]["more_motion_off_static"] = (not mo.get("skip")
        and mo["off"]["cls"] is False and mo["off"]["probe"]["anim"] == "none"
        and mo["off"]["probe"]["bg"] == "none"
        and mo["off"]["probe"]["bgc"] == "rgb(200, 211, 224)"
        and mo["off"]["probe"]["gap"] == 8 and mo["off"]["probe"]["frame"] == "8px")
    R["checks"]["more_motion_off_delete_plain"] = (not mo.get("skip")
        and mo["del"]["deleting"] == 0 and mo["del"]["data"] == mo["n0"] - 1 and mo["onBack"]["cls"] is True)

    # 批量删除：部分失败时 toast 要带原因，失败项保留选中、成功项移除
    delr = page.evaluate("""async () => {
      // 模拟用户当前正选中一个目录：删除后这个筛选不能被 load() 清掉
      const savedFolder=(TREE&&TREE.children&&TREE.children[0])?TREE.children[0].path:'';
      if(savedFolder)folderFilter=savedFolder;
      if(savedFolder)render();      /* 先让筛选落定：否则删除后的 render 会被当成「换筛选」而清空选择 */
      await new Promise(r=>setTimeout(r,260));
      /* 必须取当前真正渲染出来的卡片：虚拟滚动下 shown 前几条不一定在 DOM 里，
         拿不在 DOM 的 id 去删，删除动画根本无处可播 */
      const three=[...document.querySelectorAll('.card')].slice(0,3).map(c=>byId(c.dataset.id)).filter(Boolean);
      if(three.length<2)return {skip:true};
      selected.clear(); three.forEach(x=>selected.add(x.id));
      updateBatch();
      const okPath=three[0].path, failPath=three[1].path, failWhy='删除失败(0x20)：文件正被其他程序占用';
      window.__delFetchOrig=window.fetch;
      window.fetch=async(url,opt)=>{
        if(String(url)==='/api/delete_batch'){
          const d=JSON.parse(opt.body);
          return {ok:true,json:async()=>({ok:true,deleted:d.paths.filter(p=>p!==failPath),
            failed:[[failPath,failWhy]]})};
        }
        // 删除后重拉列表：后端真的删掉了 okPath，这里必须过滤掉，
        // 否则 refreshAfterDelete 会把「已删的图」又贴回 DATA（真机不会）
        if(String(url).startsWith('/api/files')){
          const rr=await window.__delFetchOrig(url,opt);
          const list=await rr.json();
          return {ok:true,json:async()=>list.filter(x=>x.path!==okPath)};
        }
        return window.__delFetchOrig(url,opt);
      };
      window.__toasts=[];
      const origToast=window.toast;
      window.toast=(m)=>{window.__toasts.push(String(m));};
      window.confirmDelete=()=>true;
      document.getElementById('batchDel').click();
      /* 删除动画：先抓一帧证明它在播（条纹伸开吞图 + 「已删除」覆盖层） */
      await new Promise(r=>setTimeout(r,150));
      const anim=[...document.querySelectorAll('.card.deleting')].map(c=>({
        dd:getComputedStyle(c).animationDelay,
        clip:getComputedStyle(c.querySelector('img')).clipPath,
        bg:getComputedStyle(c.querySelector('.ph'),'::before').backgroundImage.slice(0,60),
        label:(getComputedStyle(c.querySelector('.ph'),'::after').content||'')
      }));
      /* 2 张按 45ms 错开，800+2×45≈890ms 后才剔数据重排；900ms 时动画应当收尾 */
      await new Promise(r=>setTimeout(r,760));
      const mid={stillSelected:[...selected].includes(three[1].id),
        removedOk:![...selected].includes(three[0].id),
        deletingLeft:document.querySelectorAll('.card.deleting').length};
      await new Promise(r=>setTimeout(r,1500));   /* 等 refreshAfterDelete 把树计数刷回来 */
      const res={toast:window.__toasts.slice(-1)[0]||'', failPath:failPath,
        anim:anim, deletingLeft:mid.deletingLeft,
        stillSelected:mid.stillSelected, removedOk:mid.removedOk,
        savedFolder:savedFolder, folderAfter:folderFilter,
        treeOpenKept:savedFolder?treeOpen.has(savedFolder):true,
        localRemoved:!DATA.some(y=>y.path===okPath)};
      /* 不复原 fetch：refreshAfterDelete 可能还在 await 中，复原会立刻抛 Failed to fetch
         （这是最后一段测试，页面随后关闭；toast 复原即可） */
      window.toast=origToast;
      return res;
    }""")
    R["batch_delete_partial"] = delr
    R["checks"]["batch_delete_reports_reason"] = (not delr.get("skip")
        and "文件正被其他程序占用" in delr["toast"] and delr["stillSelected"] and delr["removedOk"]
        and "已删除 2 张" in delr["toast"] and ":\\" not in delr["toast"])
    # 删除动画：条纹伸开吞图（黄黑警示条）+ 多张错开 + **不要出现「已删除」字样**，跑完不留残壳
    R["checks"]["batch_delete_anim_wipe"] = (not delr.get("skip")
        and len(delr.get("anim") or []) == 2
        and all(a.get("label") in ('none', '""') for a in delr["anim"])
        and all("inset(" in a.get("clip", "") for a in delr["anim"])
        and all("242, 196, 12" in a.get("bg", "") for a in delr["anim"])
        and sorted(a.get("dd") for a in delr["anim"]) == sorted(["0s", "0.045s"])
        and delr.get("deletingLeft") == 0)
    R["checks"]["batch_delete_refresh_keeps_filter"] = (not delr.get("skip")
        and delr.get("folderAfter") == delr.get("savedFolder") and delr.get("treeOpenKept")
        and delr.get("localRemoved"))
    b.close()

R["ok"] = all(R["checks"].values()) and not R["errors"]
with open(os.path.join(RUN, "result.json"), "w", encoding="utf-8") as f:
    json.dump(R, f, ensure_ascii=False, indent=2)
print("[v27] checks=%s errors=%s ok=%s" % (R["checks"], R["errors"], R["ok"]), flush=True)
print("[v27] run=%s" % RUN, flush=True)
srv.shutdown()
