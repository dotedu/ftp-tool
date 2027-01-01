"""Real headless Edge CDP gate: four viewports x two themes across all console views and drawers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

import pytest
from websockets.sync.client import connect as ws_connect
import uvicorn

from backend.main import create_app
from backend.models import (
    ConnectionPayload,
    DirectoryRulePayload,
    JobExecutionConfig,
    JobPayload,
    NetworkRoutingRule,
    NotifierPayload,
)
from backend.settings import Settings


VIEWPORTS = [(1440, 900), (1024, 768), (768, 1024), (390, 844)]
THEMES = ["light", "dark"]

AUDIT_JS = r"""
(() => {
  const vw = window.innerWidth;
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
  };
  const doc = document.documentElement;
  const body = document.body;
  const overflow = Math.max(doc.scrollWidth, body.scrollWidth) > vw + 1;

  const interactive = [...document.querySelectorAll('button,input,select,textarea,a[href],[role="combobox"]')].filter(visible);
  const groupSelector = '.gs-form-actions,.gs-drawer-footer,.gs-modal-footer,.gs-inline-actions,.gs-segmented,.gs-rule-actions,.cell-actions-inner,.gs-active-run-head,.gs-switch-row,.gs-bottom-nav,.gs-nav,.gs-topbar-actions,.gs-tabs,.gs-page-actions,.gs-rule-editor-head,.gs-test-result-line,.gs-topbar,.gs-drawer-header,.gs-toggle-inline,.gs-form-grid';
  const groups = new Map();
  interactive.forEach((el) => {
    const group = el.closest(groupSelector);
    if (!group) return;
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(el);
  });
  const overlaps = [];
  groups.forEach((items) => {
    for (let i = 0; i < items.length; i++) {
      for (let j = i + 1; j < items.length; j++) {
        const a = items[i], b = items[j];
        if (a.contains(b) || b.contains(a)) continue;
        const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
        const ow = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
        const oh = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
        if (ow > 1 && oh > 1) {
          overlaps.push(`${a.tagName}.${a.className}|${b.tagName}.${b.className}`);
          if (overlaps.length > 5) break;
        }
      }
      if (overlaps.length > 5) break;
    }
  });

  const tableIssues = [];
  document.querySelectorAll('table').forEach((t) => {
    if (!visible(t)) return;
    const wrap = t.closest('.table-wrap');
    if (!wrap) {
      tableIssues.push('table missing .table-wrap');
      return;
    }
    const tr = t.getBoundingClientRect(), wr = wrap.getBoundingClientRect();
    if (tr.right > wr.right + 1 || tr.left < wr.left - 1) {
      tableIssues.push(`table overflow ${Math.round(tr.right)}>${Math.round(wr.right)}`);
    }
  });

  const allowedFonts = new Set(['28px', '24px', '22px', '18px', '16px', '15px', '14px', '12px', '11px']);
  const fontIssues = [];
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    if (!node.textContent || !node.textContent.trim()) continue;
    const el = node.parentElement;
    if (!el || !visible(el)) continue;
    const fs = getComputedStyle(el).fontSize;
    if (!allowedFonts.has(fs)) {
      fontIssues.push(`${el.tagName}.${String(el.className).slice(0, 40)}:${fs}:${node.textContent.trim().slice(0, 16)}`);
      if (fontIssues.length > 5) break;
    }
  }

  const primaries = [...document.querySelectorAll('.gs-btn-primary')].filter((el) => visible(el) && !el.closest('[role="dialog"]'));

  const nestedCards = [];
  document.querySelectorAll('.canvas').forEach((card) => {
    if (!visible(card)) return;
    const cs = getComputedStyle(card);
    const isCard = parseFloat(cs.borderTopWidth) > 0 && parseFloat(cs.borderTopLeftRadius) >= 12 && cs.backgroundColor !== 'rgba(0, 0, 0, 0)' && cs.backgroundColor !== 'transparent';
    if (!isCard) return;
    const cardBg = cs.backgroundColor;
    card.querySelectorAll('*').forEach((el) => {
      if (!visible(el) || el.closest('[role="dialog"]')) return;
      const s = getComputedStyle(el);
      if (parseFloat(s.borderTopWidth) > 0 && parseFloat(s.borderTopLeftRadius) >= 12 && s.backgroundColor === cardBg && el.tagName !== 'TR' && el.tagName !== 'TD' && el.tagName !== 'TH') {
        nestedCards.push(`${el.tagName}.${el.className}`);
      }
    });
  });

  let kpiEmptyGraySlot = 0;
  document.querySelectorAll('.gs-kpi-grid').forEach((g) => {
    const s = getComputedStyle(g);
    const transparent = s.backgroundColor === 'rgba(0, 0, 0, 0)' || s.backgroundColor === 'transparent';
    if (s.rowGap !== '0px' || s.columnGap !== '0px' || !transparent) kpiEmptyGraySlot += 1;
    if (g.querySelectorAll('.gs-kpi-cell').length === 0) kpiEmptyGraySlot += 1;
  });

  let mobileStrayHorizontalBorder = 0;
  let mobileActionBtnShift = 0;
  if (vw <= 767) {
    document.querySelectorAll('.canvas--list').forEach((c) => {
      const s = getComputedStyle(c);
      if (parseFloat(s.borderTopWidth) > 0 || parseFloat(s.borderBottomWidth) > 0) mobileStrayHorizontalBorder += 1;
      c.querySelectorAll(':scope > .canvas-header, :scope > .canvas-toolbar, :scope > .canvas-footer, :scope > .table-count').forEach((el) => {
        if (!visible(el)) return;
        const es = getComputedStyle(el);
        if (parseFloat(es.borderTopWidth) > 0 || parseFloat(es.borderBottomWidth) > 0) mobileStrayHorizontalBorder += 1;
      });
    });
  }

  const stackIssues = [];
  document.querySelectorAll('.cell--stack').forEach((stack) => {
    if (!visible(stack)) return;
    const kids = [...stack.children].filter(visible);
    if (kids.length < 2) return;
    const cs = getComputedStyle(stack);
    const flex = cs.display === 'flex' || cs.display === 'inline-flex';
    const gap = parseFloat(cs.flexDirection === 'column' ? cs.rowGap : cs.columnGap) || 0;
    if (!flex || gap < 4) {
      stackIssues.push(`${stack.className || 'cell--stack'} display=${cs.display} gap=${gap}`);
      return;
    }
    for (let i = 0; i + 1 < kids.length; i++) {
      const a = kids[i].getBoundingClientRect(), b = kids[i + 1].getBoundingClientRect();
      let adjacent;
      if (cs.flexDirection === 'column') {
        adjacent = b.top - a.bottom;
      } else if (Math.abs(b.top - a.top) > Math.max(a.height, b.height) * 0.5) {
        adjacent = b.top - a.bottom;
      } else {
        adjacent = b.left - a.right;
      }
      if (adjacent < 2) {
        stackIssues.push(`stuck ${kids[i].className || 'child'}|${kids[i + 1].className || 'child'} gap=${adjacent.toFixed(1)}`);
      }
    }
  });

  const messageAlignIssues = [];
  document.querySelectorAll('td.logs-message, td[data-label="消息"]').forEach((td) => {
    if (!visible(td)) return;
    const value = td.querySelector('.cell-value') || td;
    const ta = getComputedStyle(value).textAlign;
    if (ta !== 'left' && ta !== 'start') messageAlignIssues.push(`message text-align=${ta}`);
  });

  const iconIssues = [];
  document.querySelectorAll('button').forEach((btn) => {
    if (!visible(btn)) return;
    const text = btn.textContent.replace(/\s+/g, ' ').trim();
    const svg = btn.querySelector('svg');
    const cls = svg ? String(svg.getAttribute('class') || '') : '';
    if (text === '停用' && (cls.includes('lucide-pause') || !(cls.includes('lucide-ban') || cls.includes('lucide-power')))) {
      iconIssues.push(`停用 icon=${cls}`);
    }
    if (text === '启用' && !(cls.includes('lucide-power') || cls.includes('lucide-play'))) {
      iconIssues.push(`启用 icon=${cls}`);
    }
    if ((text === '暂停' || text === '继续') && !cls.includes(text === '暂停' ? 'lucide-pause' : 'lucide-play')) {
      iconIssues.push(`${text} icon=${cls}`);
    }
  });

  const actionRowIssues = [];
  document.querySelectorAll('.cell-actions-inner').forEach((row) => {
    if (!visible(row)) return;
    const buttons = [...row.querySelectorAll('button')].filter(visible);
    if (buttons.length < 2) return;
    const heights = buttons.map((b) => b.getBoundingClientRect().height);
    if (Math.max(...heights) - Math.min(...heights) > 1.5) {
      actionRowIssues.push(`button heights differ ${heights.map((h) => h.toFixed(1)).join('/')}`);
    }
    const cs = getComputedStyle(row);
    if (vw <= 767 && parseFloat(cs.columnGap) < 6) actionRowIssues.push(`mobile action gap=${cs.columnGap}`);
    if (vw >= 1400) {
      const tops = buttons.map((b) => Math.round(b.getBoundingClientRect().top));
      if (Math.max(...tops) - Math.min(...tops) > 1) actionRowIssues.push('desktop action buttons wrapped');
    }
  });

  let kpiGridIssues = [];
  document.querySelectorAll('.gs-kpi-grid').forEach((g) => {
    if (!visible(g)) return;
    const cells = [...g.querySelectorAll('.gs-kpi-cell')].filter(visible);
    if (cells.length !== 4) return;
    const cols = getComputedStyle(g).gridTemplateColumns.split(' ').filter(Boolean).length;
    const tops = cells.map((c) => Math.round(c.getBoundingClientRect().top));
    const widths = cells.map((c) => Math.round(c.getBoundingClientRect().width));
    if (vw <= 767) {
      if (cols !== 2) kpiGridIssues.push(`mobile KPI cols=${cols}`);
      if (Math.abs(tops[0] - tops[1]) > 1 || Math.abs(tops[2] - tops[3]) > 1 || tops[2] <= tops[0]) {
        kpiGridIssues.push(`mobile KPI rows not 2x2 tops=${tops.join(',')}`);
      }
    }
    if (vw >= 1024) {
      if (Math.max(...tops) - Math.min(...tops) > 1) kpiGridIssues.push(`desktop KPI wrapped tops=${tops.join(',')}`);
      if (Math.max(...widths) - Math.min(...widths) > 2) kpiGridIssues.push(`desktop KPI widths uneven ${widths.join(',')}`);
    }
  });

  const mobileCardStyleIssues = [];
  const logsCardIssues = [];
  const downloadCardIssues = [];
  if (vw <= 767) {
    document.querySelectorAll('table.table--cards').forEach((tbl) => {
      if (!visible(tbl)) return;
      const tbody = tbl.querySelector('tbody');
      if (!tbody || !visible(tbody)) return;
      const csBody = getComputedStyle(tbody);
      if (csBody.display === 'flex' && parseFloat(csBody.rowGap) !== 10) {
        mobileCardStyleIssues.push(`tbody row-gap=${csBody.rowGap}`);
      }
      [...tbody.children].forEach((tr) => {
        if (!visible(tr)) return;
        const cs = getComputedStyle(tr);
        if (cs.paddingTop !== '12px' || cs.paddingBottom !== '12px' || cs.paddingLeft !== '14px' || cs.paddingRight !== '14px') {
          mobileCardStyleIssues.push(`tr padding=${cs.paddingTop} ${cs.paddingRight} ${cs.paddingBottom} ${cs.paddingLeft}`);
        }
      });
    });

    document.querySelectorAll('table.table--downloads tbody tr').forEach((tr) => {
      if (!visible(tr)) return;
      tr.querySelectorAll('td').forEach((td) => {
        const before = getComputedStyle(td, '::before').content;
        if (before && before !== 'none' && before !== 'normal') {
          downloadCardIssues.push(`td label visible: ${td.getAttribute('data-label')}`);
          return;
        }
      });
      const rate = tr.querySelector('td[data-label="速率"]');
      const eta = tr.querySelector('td[data-label="ETA"]');
      if ((rate && visible(rate)) || (eta && visible(eta))) downloadCardIssues.push('rate/eta columns still visible');
      const extra = tr.querySelector('.transfers-progress-extra');
      if (!extra || !visible(extra)) downloadCardIssues.push('progress extra summary hidden');
      const actions = tr.querySelector('td.cell-actions');
      const progressTd = tr.querySelector('td[data-label="进度"]');
      const buttons = actions ? [...actions.querySelectorAll('button')].filter(visible) : [];
      if (!actions || buttons.length < 2) {
        downloadCardIssues.push('download card actions missing');
        return;
      }
      if (progressTd && actions.getBoundingClientRect().top < progressTd.getBoundingClientRect().bottom - 1) {
        downloadCardIssues.push('actions not on their own row');
      }
      const trRect = tr.getBoundingClientRect();
      const padRight = parseFloat(getComputedStyle(tr).paddingRight) || 0;
      const rightEdge = trRect.right - padRight;
      const lastBtn = buttons[buttons.length - 1].getBoundingClientRect();
      if (Math.abs(rightEdge - lastBtn.right) > 2) {
        downloadCardIssues.push(`actions not right aligned delta=${(rightEdge - lastBtn.right).toFixed(1)}`);
      }
      const heights = buttons.map((b) => b.getBoundingClientRect().height);
      if (Math.max(...heights) - Math.min(...heights) > 1.5) downloadCardIssues.push('download action heights differ');
    });

    document.querySelectorAll('table.table--logs tbody tr').forEach((tr) => {
      if (!visible(tr)) return;
      const msg = tr.querySelector('td.logs-message');
      if (!msg || !visible(msg)) {
        logsCardIssues.push('logs message cell missing');
        return;
      }
      const trRect = tr.getBoundingClientRect();
      const cs = getComputedStyle(tr);
      const contentWidth = trRect.width - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
      const msgRect = msg.getBoundingClientRect();
      if (msgRect.width < contentWidth - 4) {
        logsCardIssues.push(`message not full width ${msgRect.width.toFixed(0)}/${contentWidth.toFixed(0)}`);
      }
      if (Math.abs(msgRect.left - (trRect.left + parseFloat(cs.paddingLeft))) > 2) {
        logsCardIssues.push('message not left aligned');
      }
      const timeTd = tr.querySelector('td[data-label="时间"]');
      const levelTd = tr.querySelector('td[data-label="级别"]');
      if (timeTd && levelTd && visible(timeTd) && visible(levelTd)) {
        const a = timeTd.getBoundingClientRect(), b = levelTd.getBoundingClientRect();
        if (Math.abs((a.top + a.height / 2) - (b.top + b.height / 2)) > 2) logsCardIssues.push('time/level not merged on top row');
      }
      tr.querySelectorAll('.log-meta--empty').forEach((td) => {
        if (visible(td)) logsCardIssues.push('empty log meta still visible');
      });
    });

    const filter = [...document.querySelectorAll('.transfers-filter')].filter(visible)[0];
    const tabs = [...document.querySelectorAll('.transfers-toolbar .gs-tabs')].filter(visible)[0];
    if (filter && tabs) {
      const gap = filter.getBoundingClientRect().top - tabs.getBoundingClientRect().bottom;
      if (gap < 8) downloadCardIssues.push(`filter gap=${gap.toFixed(1)}`);
      if (Math.abs(filter.getBoundingClientRect().width - tabs.getBoundingClientRect().width) > 2) {
        downloadCardIssues.push('filter not full width');
      }
    }
  }

  if (vw <= 767) {
    document.querySelectorAll('table.table--cards tbody tr').forEach((tr) => {
      if (!visible(tr)) return;
      const actionTd = tr.querySelector('td.cell-actions');
      if (!actionTd || !visible(actionTd)) return;
      if (tr.closest('.table--downloads')) return;
      const btn = actionTd.querySelector('.cell-actions-inner button');
      if (!btn) return;
      const valueTds = [...tr.querySelectorAll('td')].filter((td) => !td.classList.contains('cell-actions') && visible(td));
      let valueEl = null;
      for (const td of valueTds) {
        const child = td.querySelector('span,select,input,button,a');
        if (child) { valueEl = child; break; }
      }
      if (!valueEl && valueTds[0]) valueEl = valueTds[0];
      if (!valueEl) return;
      const a = btn.getBoundingClientRect().left;
      const b = valueEl.getBoundingClientRect().left;
      mobileActionBtnShift = Math.max(mobileActionBtnShift, Math.abs(a - b));
    });
  }

  const h1Visible = [...document.querySelectorAll('h1')].filter(visible).length;
  const headers = [...document.querySelectorAll('.gs-page-header')].filter(visible).length;
  return {
    overflow,
    overlaps,
    tableIssues,
    fontIssues,
    primaryCount: primaries.length,
    nestedCards,
    kpiEmptyGraySlot,
    mobileStrayHorizontalBorder,
    mobileActionBtnShift,
    stackIssues,
    messageAlignIssues,
    iconIssues,
    actionRowIssues,
    kpiGridIssues,
    mobileCardStyleIssues,
    logsCardIssues,
    downloadCardIssues,
    h1Visible,
    headers,
    scrollWidth: Math.max(doc.scrollWidth, body.scrollWidth),
    innerWidth: vw,
    theme: document.documentElement.getAttribute('data-theme'),
    dialogOpen: !!document.querySelector('[role="dialog"]'),
    bodySurface: document.body.getAttribute('data-surface'),
  };
})()
"""


class CDP:
    def __init__(self, ws) -> None:
        self.ws = ws
        self.next_id = 0
        self.events: list[dict] = []

    def send(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        req_id = self.next_id
        self.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv(timeout=30)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    def drain(self) -> None:
        while True:
            try:
                raw = self.ws.recv(timeout=0.05)
            except TimeoutError:
                break
            except Exception:
                break
            self.events.append(json.loads(raw))

    def clear_events(self) -> None:
        self.drain()
        self.events.clear()

    def errors(self) -> list[str]:
        self.drain()
        out: list[str] = []
        for ev in self.events:
            method = ev.get("method")
            params = ev.get("params", {})
            if method == "Runtime.exceptionThrown":
                out.append(f"pageerror: {params.get('exceptionDetails', {}).get('text')}")
            elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
                args = params.get("args", [])
                text = " ".join(str(a.get("value", a.get("description", ""))) for a in args)
                out.append(f"console.error: {text[:200]}")
            elif method == "Network.responseReceived":
                resp = params.get("response", {})
                if int(resp.get("status", 0)) >= 400:
                    out.append(f"http {resp.get('status')}: {resp.get('url')}")
            elif method == "Log.entryAdded":
                entry = params.get("entry", {})
                if entry.get("level") == "error":
                    out.append(f"log: {entry.get('text')}")
        return out

    def eval(self, expression: str):
        res = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if res.get("exceptionDetails"):
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _edge_path() -> str:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    raise RuntimeError("Microsoft Edge not found")


def _seed_app_data(app, settings: Settings) -> None:
    db = app.state.db
    reg = app.state.registries
    sftp_conn = db.create_connection(
        ConnectionPayload(
            name="实验室 SFTP",
            protocol="sftp",
            host="192.168.10.20",
            port=22,
            username="sync",
            password="DemoConnectionPassword",
            auth_type="password",
            proxy_policy="auto",
            max_concurrent_sessions=3,
            timeout_seconds=30,
        )
    )
    db.pin_connection_host_key(
        sftp_conn["id"],
        key_type="ssh-ed25519",
        key_base64="AAAAC3NzaC1lZDI1NTE5AAAAIDemoHostKeyMaterial",
        fingerprint="SHA256:DemoFingerprintAbCdEfGhIjKlMnOpQrStUvWxYz1234567",
    )
    db.create_connection(
        ConnectionPayload(
            name="本地 FTP",
            protocol="ftp",
            host="192.168.10.21",
            port=21,
            username="ftpuser",
            password="DemoFtpPassword",
            auth_type="password",
            proxy_policy="direct",
            passive_mode=True,
            encoding="utf-8",
            max_concurrent_sessions=2,
        )
    )
    job = db.create_job(
        JobPayload(
            name="固件同步",
            enabled=True,
            schedule="*/30 * * * *",
            connection_ref=sftp_conn["id"],
            execution=JobExecutionConfig(mode="serial", retry_count=3, retry_delay_seconds=3.0, timeout_seconds=60),
            directory_rules=[
                DirectoryRulePayload(
                    name="主固件",
                    remote_path="/firmware/cp4",
                    target_subdir="cp4",
                    recursive=True,
                    exclude_dirs=["archive"],
                    include=["*.puf"],
                ),
                DirectoryRulePayload(
                    name="备用固件",
                    remote_path="/firmware/rmc4",
                    target_subdir="rmc4",
                    recursive=False,
                ),
            ],
        ),
        settings.download_dir,
    )
    run_id = db.create_job_run(job_id=job.id, job_name=job.name, trigger_type="schedule")
    db.finish_job_run(
        run_id,
        job_id=job.id,
        status="success",
        scanned_files=8,
        downloaded_files=3,
        downloaded_bytes=184320,
        skipped_files=5,
        failed_files=0,
        pruned_dirs=1,
        error_message=None,
        summary={"duration_seconds": 2.4, "rules": []},
    )
    fail_run_id = db.create_job_run(job_id=job.id, job_name=job.name, trigger_type="manual_job")
    db.finish_job_run(
        fail_run_id,
        job_id=job.id,
        status="failed",
        scanned_files=2,
        downloaded_files=0,
        downloaded_bytes=0,
        skipped_files=0,
        failed_files=2,
        pruned_dirs=0,
        error_message="connection refused",
        summary={"rules": []},
    )
    proxy_cfg = db.get_network_proxy_config()
    proxy_cfg.enabled = True
    proxy_cfg.host = "192.168.50.2"
    proxy_cfg.port = 7890
    proxy_cfg.rules.append(
        NetworkRoutingRule(type="domain_suffix", pattern="corp.example", action="PROXY", remark="公司域名")
    )
    db.save_network_proxy_config(proxy_cfg)
    notifier_cap = reg.notifiers.capabilities()[0]
    db.create_notifier(
        NotifierPayload(
            name="运维群通知",
            channel_type=notifier_cap.channel_type,
            enabled=True,
            proxy_policy="auto",
            config={
                "webhook_url": "https://example.invalid/hook",
                "events": ["job.new_files_synced", "job.failed"],
            },
        ),
        notifier_cap.secret_fields,
    )
    now = datetime.now(timezone.utc).isoformat()
    for idx, (level, msg) in enumerate(
        [
            ("INFO", "Job 固件同步 started"),
            ("INFO", "Rule 主固件 scanned 8 files"),
            ("WARNING", "Retry attempt 1/4"),
            ("ERROR", "connection refused"),
            ("INFO", "Job 固件同步 completed"),
        ]
    ):
        db.append_log_entry(
            {
                "timestamp": now,
                "level": level,
                "logger": "fileflow.engine",
                "job_id": job.id,
                "job_name": job.name,
                "rule_id": job.directory_rules[idx % len(job.directory_rules)].id,
                "rule_name": job.directory_rules[idx % len(job.directory_rules)].name,
                "run_id": run_id,
                "message": msg,
            }
        )
    db.append_log_entry(
        {
            "timestamp": now,
            "level": "DEBUG",
            "logger": "fileflow.engine",
            "message": "SSH keepalive ping",
        }
    )


def _wait_until(cdp: CDP, expression: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = cdp.eval(expression)
            if last:
                return
        except Exception as exc:
            last = str(exc)
        time.sleep(0.05)
    raise AssertionError(f"timeout waiting for {expression!r} (last={last!r})")


def _click_text(cdp: CDP, text: str, *, scope: str = "document") -> None:
    expr = f"""
(() => {{
  const root = {scope};
  const els = [...root.querySelectorAll('button,a')];
  const el = els.find((e) => {{
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    if (r.width <= 0 || r.height <= 0 || s.display === 'none' || s.visibility === 'hidden') return false;
    return e.textContent.replace(/\\s+/g, ' ').trim() === {json.dumps(text)} || e.getAttribute('aria-label') === {json.dumps(text)};
  }});
  if (!el) return false;
  el.click();
  return true;
}})()
"""
    if not cdp.eval(expr):
        raise AssertionError(f"button not found: {text}")


def _click_text_focused(cdp: CDP, text: str) -> None:
    expr = f"""
(() => {{
  const els = [...document.querySelectorAll('button,a')];
  const el = els.find((e) => {{
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    if (r.width <= 0 || r.height <= 0 || s.display === 'none' || s.visibility === 'hidden') return false;
    return e.textContent.replace(/\\s+/g, ' ').trim() === {json.dumps(text)} || e.getAttribute('aria-label') === {json.dumps(text)};
  }});
  if (!el) return false;
  window.__focusOpener = el;
  el.focus();
  el.click();
  return true;
}})()
"""
    if not cdp.eval(expr):
        raise AssertionError(f"button not found: {text}")


def _open_advanced_settings(cdp: CDP) -> bool:
    return bool(
        cdp.eval(
            """(() => {
  const details = document.querySelector('details.gs-advanced');
  if (!details) return false;
  if (!details.open) {
    const summary = details.querySelector('summary');
    if (summary) summary.click();
  }
  return details.open;
})()"""
        )
    )


def _send_key(cdp: CDP, key: str, code: str, vk: int, modifiers: int = 0) -> None:
    params = {
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
        "modifiers": modifiers,
    }
    cdp.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", **params})
    cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", **params})


def _type_with_focus_probe(
    cdp: CDP, selector: str, text: str, context: str, failures: list[str]
) -> None:
    ready = cdp.eval(f"""(() => {{
      const el = document.querySelector({json.dumps(selector)});
      if (!el) return false;
      el.focus();
      if (typeof el.setSelectionRange === 'function') {{
        try {{ el.setSelectionRange(el.value.length, el.value.length); }} catch (err) {{}}
      }}
      window.__focusProbe = el;
      return document.activeElement === el;
    }})()""")
    if not ready:
        failures.append(f"[{context}] unable to focus input {selector}")
        return
    initial = str(cdp.eval("window.__focusProbe.value") or "")
    for index, ch in enumerate(text):
        cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": ch, "text": ch, "unmodifiedText": ch})
        cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch})
        time.sleep(0.03)
        state = cdp.eval("""(() => {
          const el = window.__focusProbe;
          const active = document.activeElement;
          return {
            same: !!el && active === el && el.isConnected,
            activeTag: active ? active.tagName : null,
            activeLabel: active ? (active.id || active.getAttribute('aria-label') || String(active.className).slice(0, 40)) : null,
            value: el ? el.value : null,
          };
        })()""")
        if not state["same"]:
            failures.append(
                f"[{context}] focus lost after keystroke {index + 1} on {selector}: "
                f"activeElement={state['activeTag']}#{state['activeLabel']} value={state['value']!r}"
            )
            return
    time.sleep(0.05)
    final_value = str(cdp.eval("window.__focusProbe && window.__focusProbe.value") or "")
    expected = initial + text
    if final_value != expected:
        failures.append(
            f"[{context}] value mismatch on {selector}: expected={expected!r} actual={final_value!r}"
        )


def _assert_focus_trap_and_escape(cdp: CDP, context: str, failures: list[str]) -> None:
    info = cdp.eval("""(() => {
      const dialog = document.querySelector('[role="dialog"]');
      if (!dialog) return { error: 'dialog missing' };
      const sel = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
      const items = [...dialog.querySelectorAll(sel)].filter((el) => el.offsetParent !== null);
      if (items.length < 2) return { error: 'too few focusable items: ' + items.length };
      window.__trapFirst = items[0];
      window.__trapLast = items[items.length - 1];
      window.__trapLast.focus();
      return { ok: document.activeElement === window.__trapLast, count: items.length };
    })()""")
    if not info.get("ok"):
        failures.append(f"[{context}] focus trap setup failed: {info}")
        return
    _send_key(cdp, "Tab", "Tab", 9)
    time.sleep(0.05)
    if not cdp.eval("document.activeElement === window.__trapFirst"):
        failures.append(f"[{context}] Tab did not wrap from last to first focusable")
    _send_key(cdp, "Tab", "Tab", 9, modifiers=8)
    time.sleep(0.05)
    if not cdp.eval("document.activeElement === window.__trapLast"):
        failures.append(f"[{context}] Shift+Tab did not wrap from first to last focusable")
    _send_key(cdp, "Escape", "Escape", 27)
    deadline = time.time() + 5
    while time.time() < deadline and cdp.eval("!!document.querySelector('[role=\"dialog\"]')"):
        time.sleep(0.05)
    if cdp.eval("!!document.querySelector('[role=\"dialog\"]')"):
        failures.append(f"[{context}] Escape did not close dialog")
        return
    if not cdp.eval("document.activeElement === window.__focusOpener"):
        failures.append(f"[{context}] focus was not restored to opener after dialog close")


def _read_devtools_port(port_file: Path, timeout: float = 10.0) -> int:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        if port_file.exists():
            try:
                lines = port_file.read_text(encoding="utf-8").strip().splitlines()
                if lines and lines[0].strip():
                    return int(lines[0].strip())
            except (OSError, ValueError) as exc:
                last_error = exc
        time.sleep(0.05)
    raise AssertionError(f"Edge did not expose readable DevToolsActivePort: {last_error}")


def _launch_edge_cdp(profile_dir: Path):
    profile_dir.mkdir(parents=True, exist_ok=True)
    edge = subprocess.Popen(
        [
            _edge_path(),
            "--headless=new",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--noerrdialogs",
            "--do-not-de-elevate",
            "--disable-gpu",
            "--disable-extensions",
            "--hide-scrollbars",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    port_file = profile_dir / "DevToolsActivePort"
    deadline = time.time() + 20
    while time.time() < deadline and not port_file.exists():
        time.sleep(0.05)
    devtools_port = _read_devtools_port(port_file)
    deadline = time.time() + 10
    ws_url = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{devtools_port}/json/list", timeout=2) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            pages = [t for t in targets if t.get("type") == "page"]
            if pages:
                ws_url = pages[0]["webSocketDebuggerUrl"]
                break
        except Exception:
            time.sleep(0.1)
    if not ws_url:
        raise AssertionError("No page target in Edge CDP")
    ws = ws_connect(ws_url, origin=None, proxy=None, max_size=None, open_timeout=15, legacy=True)
    cdp = CDP(ws)
    cdp.send("Page.enable")
    cdp.send("Runtime.enable")
    cdp.send("Network.enable")
    cdp.send("Log.enable")
    return edge, ws, cdp


def _audit(cdp: CDP) -> dict:
    return cdp.eval(AUDIT_JS)


def _assert_audit(metrics: dict, context: str, failures: list[str], *, expect_dialog: bool | None = None) -> None:
    loc = f"[{context}]"
    if metrics.get("bodySurface") != "console":
        failures.append(f"{loc} body[data-surface] != console")
    if not metrics.get("theme"):
        failures.append(f"{loc} missing data-theme")
    if metrics.get("overflow"):
        failures.append(f"{loc} horizontal overflow scrollWidth={metrics.get('scrollWidth')} innerWidth={metrics.get('innerWidth')}")
    if metrics.get("overlaps"):
        failures.append(f"{loc} overlapping controls: {metrics['overlaps']}")
    if metrics.get("tableIssues"):
        failures.append(f"{loc} table wrap issues: {metrics['tableIssues']}")
    if metrics.get("fontIssues"):
        failures.append(f"{loc} illegal font sizes: {metrics['fontIssues']}")
    if int(metrics.get("primaryCount", 0)) > 1:
        failures.append(f"{loc} primary CTA count {metrics.get('primaryCount')} > 1")
    if metrics.get("nestedCards"):
        failures.append(f"{loc} nested cards: {metrics['nestedCards']}")
    if int(metrics.get("kpiEmptyGraySlot", 0)) != 0:
        failures.append(f"{loc} kpiEmptyGraySlot={metrics.get('kpiEmptyGraySlot')}")
    if int(metrics.get("mobileStrayHorizontalBorder", 0)) != 0:
        failures.append(f"{loc} mobileStrayHorizontalBorder={metrics.get('mobileStrayHorizontalBorder')}")
    if float(metrics.get("mobileActionBtnShift", 0)) >= 4:
        failures.append(f"{loc} mobileActionBtnShift={metrics.get('mobileActionBtnShift')}")
    for key, label in (
        ("stackIssues", "stacked text without gap"),
        ("messageAlignIssues", "message text not left aligned"),
        ("iconIssues", "ambiguous action icon"),
        ("actionRowIssues", "action button row issues"),
        ("kpiGridIssues", "KPI grid layout issues"),
        ("mobileCardStyleIssues", "mobile card padding/gap issues"),
        ("logsCardIssues", "mobile log card issues"),
        ("downloadCardIssues", "mobile download card / filter issues"),
    ):
        if metrics.get(key):
            failures.append(f"{loc} {label}: {metrics[key]}")
    if int(metrics.get("h1Visible", 0)) > 1:
        failures.append(f"{loc} visible h1 count {metrics.get('h1Visible')} > 1")
    if int(metrics.get("headers", 0)) > 1:
        failures.append(f"{loc} visible page headers {metrics.get('headers')} > 1")
    if expect_dialog is True and not metrics.get("dialogOpen"):
        failures.append(f"{loc} expected open dialog/drawer")
    if expect_dialog is False and metrics.get("dialogOpen"):
        failures.append(f"{loc} unexpected open dialog/drawer")


def test_ui_v162_four_viewports_two_themes_browser_gate(tmp_path: Path) -> None:
    dist_index = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
    assert dist_index.exists(), "frontend/dist not built; run pnpm build before pytest"

    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
        auth_enabled=False,
    )
    settings.ensure_directories()
    app = create_app(settings)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started, "uvicorn test server failed to start"
    _seed_app_data(app, settings)
    base_url = f"http://127.0.0.1:{port}/"

    profile_dir = tmp_path / "edge-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    edge = None
    ws = None
    failures: list[str] = []
    try:
        edge = subprocess.Popen(
            [
                _edge_path(),
                "--headless=new",
                "--remote-debugging-port=0",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--noerrdialogs",
                "--do-not-de-elevate",
                "--disable-gpu",
                "--disable-extensions",
                "--hide-scrollbars",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        port_file = profile_dir / "DevToolsActivePort"
        deadline = time.time() + 20
        while time.time() < deadline and not port_file.exists():
            time.sleep(0.05)
        devtools_port = _read_devtools_port(port_file)
        deadline = time.time() + 10
        ws_url = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{devtools_port}/json/list", timeout=2) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                pages = [t for t in targets if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url, "No page target in Edge CDP"

        ws = ws_connect(ws_url, origin=None, proxy=None, max_size=None, open_timeout=15, legacy=True)
        cdp = CDP(ws)
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Network.enable")
        cdp.send("Log.enable")

        for width, height in VIEWPORTS:
            for theme in THEMES:
                cdp.clear_events()
                cdp.send(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width <= 430},
                )
                cdp.send("Page.navigate", {"url": f"{base_url}?case={width}-{height}-{theme}"})
                _wait_until(cdp, "document.readyState === 'complete' && !!document.querySelector('h1') && document.querySelectorAll('.gs-skeleton').length === 0")
                if cdp.eval("document.documentElement.getAttribute('data-theme')") != theme:
                    if cdp.eval("document.documentElement.getAttribute('data-theme')") is None and theme == "light":
                        pass
                    else:
                        _click_text(cdp, "切换暗色" if theme == "dark" else "切换亮色")
                        _wait_until(cdp, f"document.documentElement.getAttribute('data-theme') === {json.dumps(theme)}")
                time.sleep(0.15)
                cdp.drain()
                for err in cdp.errors():
                    failures.append(f"[{width}x{height}/{theme}/initial] {err}")

                steps: list[tuple[str, callable, str, bool | None]] = []
                steps.append(("概览", lambda: _click_text(cdp, "概览"), "document.querySelector('h1')?.textContent === '概览' && !!document.querySelector('.gs-kpi-grid') && document.querySelectorAll('.gs-skeleton').length === 0", False))
                steps.append(("下载列表", lambda: _click_text(cdp, "下载列表"), "document.querySelector('h1')?.textContent === '下载列表' && document.querySelectorAll('.gs-kpi-cell').length === 4 && document.querySelectorAll('.gs-tabs [role=\"tab\"]').length === 4 && document.querySelectorAll('.gs-skeleton').length === 0", False))
                steps.append(("同步任务", lambda: _click_text(cdp, "同步任务"), "document.querySelector('h1')?.textContent === '同步任务' && document.querySelectorAll('.gs-skeleton').length === 0", False))
                steps.append(("新建任务抽屉", lambda: _click_text(cdp, "新建任务"), "!!document.querySelector('[role=\"dialog\"]')", True))
                steps.append(("关闭任务抽屉", lambda: _click_text(cdp, "取消", scope="document.querySelector('[role=\"dialog\"]')"), "!document.querySelector('[role=\"dialog\"]')", False))
                steps.append(("连接配置", lambda: _click_text(cdp, "连接配置"), "document.querySelector('h1')?.textContent === '连接配置' && document.querySelectorAll('.gs-skeleton').length === 0", False))
                steps.append(("运行日志", lambda: _click_text(cdp, "运行日志"), "document.querySelector('h1')?.textContent === '运行日志' && document.querySelectorAll('.gs-skeleton').length === 0", False))
                steps.append(("系统设置-旁路由", lambda: _click_text(cdp, "系统设置"), "document.querySelector('h1')?.textContent === '系统设置' && !document.querySelector('.gs-skeleton') && document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '旁路由'", False))
                steps.append(("系统设置-通知推送", lambda: _click_text(cdp, "通知推送"), "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '通知推送' && document.querySelectorAll('.gs-skeleton').length === 0", False))
                steps.append(("新增渠道抽屉", lambda: _click_text(cdp, "新增渠道"), "!!document.querySelector('[role=\"dialog\"]')", True))
                steps.append(("关闭渠道抽屉", lambda: _click_text(cdp, "取消", scope="document.querySelector('[role=\"dialog\"]')"), "!document.querySelector('[role=\"dialog\"]')", False))
                steps.append(("系统设置-存储安全", lambda: _click_text(cdp, "存储安全"), "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '存储安全' && !!document.querySelector('.gs-kv-grid') && document.querySelectorAll('.gs-skeleton').length === 0", False))

                for label, action, wait_expr, expect_dialog in steps:
                    cdp.clear_events()
                    action()
                    _wait_until(cdp, wait_expr)
                    time.sleep(0.12)
                    cdp.drain()
                    context = f"{width}x{height}/{theme}/{label}"
                    metrics = _audit(cdp)
                    _assert_audit(metrics, context, failures, expect_dialog=expect_dialog)
                    for err in cdp.errors():
                        failures.append(f"[{context}] {err}")
                if failures:
                    break
            if failures:
                break
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        if edge is not None:
            try:
                edge.terminate()
                edge.wait(timeout=5)
            except Exception:
                try:
                    edge.kill()
                except Exception:
                    pass
        shutil.rmtree(profile_dir, ignore_errors=True)
        try:
            server.should_exit = True
            thread.join(timeout=8)
        except Exception:
            pass

    assert not failures, "UI browser gate failures:\n" + "\n".join(failures[:40])


def test_ui_v162_text_input_focus_retention(tmp_path: Path) -> None:
    dist_index = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
    assert dist_index.exists(), "frontend/dist not built; run pnpm build before pytest"

    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
        auth_enabled=False,
    )
    settings.ensure_directories()
    app = create_app(settings)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started, "uvicorn test server failed to start"
    _seed_app_data(app, settings)
    base_url = f"http://127.0.0.1:{port}/"

    profile_dir = tmp_path / "edge-profile-focus"
    edge = None
    ws = None
    failures: list[str] = []
    try:
        edge, ws, cdp = _launch_edge_cdp(profile_dir)
        cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        cdp.clear_events()
        cdp.send("Page.navigate", {"url": f"{base_url}?case=focus-retention"})
        _wait_until(
            cdp,
            "document.readyState === 'complete' && !!document.querySelector('h1') && document.querySelectorAll('.gs-skeleton').length === 0",
        )

        # 任务抽屉
        _click_text(cdp, "同步任务")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '同步任务' && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        _click_text_focused(cdp, "新建任务")
        _wait_until(cdp, "!!document.querySelector('[role=\"dialog\"]')")
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#job-name", "focusjob", "任务抽屉/任务名称", failures)
        if not _open_advanced_settings(cdp):
            failures.append("[任务抽屉/高级设置] unable to open advanced settings")
        time.sleep(0.05)
        _type_with_focus_probe(cdp, "#job-root", "focusroot", "任务抽屉/目标根目录", failures)
        _type_with_focus_probe(cdp, "#job-schedule", "focuscron", "任务抽屉/Cron表达式", failures)
        _type_with_focus_probe(cdp, 'input[id^="rule-name-"]', "focusrule", "任务抽屉/规则名称", failures)
        _type_with_focus_probe(cdp, 'input[id^="rule-subdir-"]', "focusdir", "任务抽屉/本地子目录", failures)
        _assert_focus_trap_and_escape(cdp, "任务抽屉/Tab与Esc", failures)

        # 连接抽屉
        _click_text(cdp, "连接配置")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '连接配置' && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        _click_text_focused(cdp, "新建连接")
        _wait_until(cdp, "!!document.querySelector('[role=\"dialog\"]')")
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#conn-name", "focusconn", "连接抽屉/名称", failures)
        _type_with_focus_probe(cdp, "#conn-host", "focushost", "连接抽屉/主机", failures)
        _type_with_focus_probe(cdp, "#conn-user", "focususer", "连接抽屉/用户名", failures)
        _assert_focus_trap_and_escape(cdp, "连接抽屉/Tab与Esc", failures)

        # 设置表单：旁路由 + 存储安全
        _click_text(cdp, "系统设置")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '系统设置' && !document.querySelector('.gs-skeleton') && document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '旁路由'",
        )
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#proxy-host", "focusproxy", "设置/旁路由主机", failures)
        _type_with_focus_probe(cdp, "#route-host", "focusroute", "设置/路由测试目标主机", failures)
        _click_text(cdp, "存储安全")
        _wait_until(
            cdp,
            "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '存储安全' && !!document.querySelector('.gs-kv-grid') && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#set-minfree", "123456", "设置/存储最低水位", failures)
        _type_with_focus_probe(cdp, "#set-retention", "654321", "设置/存储保留天数", failures)
        _type_with_focus_probe(cdp, "#set-uid", "7654321", "设置/存储默认UID", failures)

        # 通知推送抽屉
        _click_text(cdp, "通知推送")
        _wait_until(
            cdp,
            "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '通知推送' && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        _click_text_focused(cdp, "新增渠道")
        _wait_until(cdp, "!!document.querySelector('[role=\"dialog\"]')")
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#notif-name", "focusnotif", "通知渠道抽屉/名称", failures)
        _type_with_focus_probe(cdp, "#notif-cooldown", "456789", "通知渠道抽屉/冷却时长", failures)
        _assert_focus_trap_and_escape(cdp, "通知渠道抽屉/Tab与Esc", failures)

        # 日志搜索框
        _click_text(cdp, "运行日志")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '运行日志' && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#log-search", "focuslog", "日志/搜索框", failures)

        # 登录页：开启认证后刷新进入登录页
        app.state.db.set_setting("auth_enabled", "true")
        cdp.clear_events()
        cdp.send("Page.navigate", {"url": f"{base_url}?case=focus-login"})
        _wait_until(cdp, "document.readyState === 'complete' && !!document.querySelector('#login-username')")
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#login-username", "focususr", "登录页/账号", failures)
        _type_with_focus_probe(cdp, "#login-password", "focuspwd", "登录页/密码", failures)
        _click_text(cdp, "Token 登录")
        _wait_until(cdp, "!!document.querySelector('#login-token')")
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#login-token", "focustok", "登录页/Token", failures)

        cdp.drain()
        for err in cdp.errors():
            failures.append(f"[焦点测试/console] {err}")
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        if edge is not None:
            try:
                edge.terminate()
                edge.wait(timeout=5)
            except Exception:
                try:
                    edge.kill()
                except Exception:
                    pass
        shutil.rmtree(profile_dir, ignore_errors=True)
        try:
            server.should_exit = True
            thread.join(timeout=8)
        except Exception:
            pass

    assert not failures, "Text input focus retention failures:\n" + "\n".join(failures[:40])


def test_ui_v162_run_on_startup_toggle_browser(tmp_path: Path) -> None:
    dist_index = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
    assert dist_index.exists(), "frontend/dist not built; run pnpm build before pytest"

    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
        auth_enabled=False,
    )
    settings.ensure_directories()
    app = create_app(settings)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started, "uvicorn test server failed to start"
    _seed_app_data(app, settings)
    base_url = f"http://127.0.0.1:{port}/"

    profile_dir = tmp_path / "edge-profile-startup"
    edge = None
    ws = None
    failures: list[str] = []
    try:
        edge, ws, cdp = _launch_edge_cdp(profile_dir)
        cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        cdp.clear_events()
        cdp.send("Page.navigate", {"url": f"{base_url}?case=run-on-startup"})
        _wait_until(
            cdp,
            "document.readyState === 'complete' && !!document.querySelector('h1') && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        _click_text(cdp, "同步任务")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '同步任务' && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        _click_text(cdp, "新建任务")
        _wait_until(cdp, "!!document.querySelector('[role=\"dialog\"]')")
        time.sleep(0.12)
        _type_with_focus_probe(cdp, "#job-name", "开机任务", "任务抽屉/任务名称", failures)
        cdp.eval("""(() => {
          const sel = document.querySelector('#job-conn');
          const opt = [...sel.options].find((o) => o.value);
          if (opt && sel.value !== opt.value) {
            const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
            setter.call(sel, opt.value);
            sel.dispatchEvent(new Event('change', { bubbles: true }));
          }
          return sel.value;
        })()""")
        time.sleep(0.05)
        clicked = cdp.eval("""(() => {
          const sw = document.querySelector('#job-run-on-startup');
          if (!sw) return false;
          sw.click();
          return true;
        })()""")
        if not clicked:
            failures.append("[启动即运行] switch missing")
        else:
            _wait_until(cdp, "document.querySelector('#job-run-on-startup')?.getAttribute('aria-checked') === 'true'")
        _click_text(cdp, "保存", scope="document.querySelector('[role=\"dialog\"]')")
        _wait_until(cdp, "!document.querySelector('[role=\"dialog\"]')")
        deadline = time.time() + 8
        created = None
        while time.time() < deadline:
            created = app.state.db.get_job("开机任务", settings.download_dir)
            if created is not None:
                break
            time.sleep(0.05)
        if created is None or created.run_on_startup is not True:
            failures.append(f"[启动即运行] create did not persist run_on_startup=True: {created}")

        _wait_until(
            cdp,
            "[...document.querySelectorAll('tbody tr')].some((tr) => tr.textContent.includes('开机任务'))",
        )
        opened = cdp.eval("""(() => {
          const row = [...document.querySelectorAll('tbody tr')].find((tr) => tr.textContent.includes('开机任务'));
          if (!row) return false;
          const btn = [...row.querySelectorAll('button')].find((b) => b.textContent.trim() === '编辑');
          if (!btn) return false;
          btn.click();
          return true;
        })()""")
        if not opened:
            failures.append("[启动即运行] edit action not found for new job")
        _wait_until(cdp, "!!document.querySelector('[role=\"dialog\"]')")
        time.sleep(0.12)
        if not cdp.eval("document.querySelector('#job-run-on-startup')?.getAttribute('aria-checked') === 'true'"):
            failures.append("[启动即运行] edit drawer did not echo run_on_startup=True")
        cdp.eval("document.querySelector('#job-run-on-startup')?.click()")
        _wait_until(cdp, "document.querySelector('#job-run-on-startup')?.getAttribute('aria-checked') === 'false'")
        if not _open_advanced_settings(cdp):
            failures.append("[启动即运行/高级设置] unable to open advanced settings")
        time.sleep(0.05)
        _type_with_focus_probe(cdp, "#job-root", "focusroot", "任务抽屉/目标根目录", failures)
        _click_text(cdp, "保存", scope="document.querySelector('[role=\"dialog\"]')")
        _wait_until(cdp, "!document.querySelector('[role=\"dialog\"]')")
        deadline = time.time() + 8
        updated = None
        while time.time() < deadline:
            updated = app.state.db.get_job("开机任务", settings.download_dir)
            if updated is not None and updated.run_on_startup is False:
                break
            time.sleep(0.05)
        if updated is None or updated.run_on_startup is not False:
            failures.append(f"[启动即运行] update did not persist run_on_startup=False: {updated}")

        cdp.drain()
        for err in cdp.errors():
            failures.append(f"[启动即运行/console] {err}")
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        if edge is not None:
            try:
                edge.terminate()
                edge.wait(timeout=5)
            except Exception:
                try:
                    edge.kill()
                except Exception:
                    pass
        shutil.rmtree(profile_dir, ignore_errors=True)
        try:
            server.should_exit = True
            thread.join(timeout=8)
        except Exception:
            pass

    assert not failures, "run_on_startup browser failures:\n" + "\n".join(failures[:40])


def test_ui_v162_transfers_and_path_preview_browser(tmp_path: Path) -> None:
    dist_index = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
    assert dist_index.exists(), "frontend/dist not built; run pnpm build before pytest"

    download_dir = (tmp_path / "download").resolve()
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=download_dir,
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
        auth_enabled=False,
        is_container=True,
        allowed_download_roots=(download_dir,),
    )
    settings.ensure_directories()
    app = create_app(settings)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started, "uvicorn test server failed to start"
    _seed_app_data(app, settings)

    job = app.state.db.list_jobs(settings.download_dir)[0]
    second_job = app.state.db.create_job(
        JobPayload(
            name="快思聪-软件",
            enabled=True,
            schedule="0 * * * *",
            connection_ref=job.connection_ref,
            execution=JobExecutionConfig(mode="serial", retry_count=2, retry_delay_seconds=3.0, timeout_seconds=60),
            directory_rules=[
                DirectoryRulePayload(
                    name="软件包",
                    remote_path="/software",
                    target_subdir="software",
                    recursive=False,
                )
            ],
        ),
        settings.download_dir,
    )
    rule = job.directory_rules[0]
    now = datetime.now(timezone.utc).isoformat()
    with app.state.db.write_tx() as conn:
        conn.execute(
            "UPDATE jobs SET last_status = ?, last_error = ?, last_run_at = ? WHERE id = ?",
            ("paused", "Paused by user", now, job.id),
        )
    locks = app.state.engine.locks
    locks.set_downloading(
        (rule.id, "/firmware/cp4/fw.puf"),
        {
            "job_id": job.id,
            "job_name": job.name,
            "rule_id": rule.id,
            "rule_name": rule.name,
            "filename": "fw.puf",
            "remote_path": "/firmware/cp4/fw.puf",
            "local_path": str(download_dir / "cp4" / "fw.puf"),
            "downloaded_bytes": 1048576,
            "total_bytes": 4194304,
            "percent": 25.0,
            "speed_bps": 524288.0,
            "eta_seconds": 6.0,
            "started_at": now,
        },
    )
    locks.set_rule_queued(
        job_id=job.id,
        job_name=job.name,
        rule_id=rule.id,
        rule_name=rule.name,
        entries=[
            {
                "job_id": job.id,
                "job_name": job.name,
                "rule_id": rule.id,
                "rule_name": rule.name,
                "filename": "next.puf",
                "remote_path": "/firmware/cp4/next.puf",
                "local_path": str(download_dir / "cp4" / "next.puf"),
                "total_bytes": 2097152,
            }
        ],
    )
    locks.add_recent(
        {
            "job_id": job.id,
            "job_name": job.name,
            "rule_id": rule.id,
            "rule_name": rule.name,
            "filename": "done.puf",
            "remote_path": "/firmware/cp4/done.puf",
            "local_path": str(download_dir / "cp4" / "done.puf"),
            "status": "completed",
            "downloaded_bytes": 3145728,
            "total_bytes": 3145728,
            "finished_at": now,
        }
    )
    base_url = f"http://127.0.0.1:{port}/"

    profile_dir = tmp_path / "edge-profile-transfers"
    edge = None
    ws = None
    failures: list[str] = []
    try:
        edge, ws, cdp = _launch_edge_cdp(profile_dir)
        cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        cdp.clear_events()
        cdp.send("Page.navigate", {"url": f"{base_url}?case=transfers-preview"})
        _wait_until(
            cdp,
            "document.readyState === 'complete' && !!document.querySelector('h1') && document.querySelectorAll('.gs-skeleton').length === 0",
        )

        _click_text(cdp, "查看下载列表")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '下载列表' && document.querySelectorAll('.gs-kpi-cell').length === 4 && document.querySelectorAll('.gs-tabs [role=\"tab\"]').length === 4 && document.body.textContent.includes('fw.puf')",
        )
        time.sleep(0.12)
        cdp.drain()
        _assert_audit(_audit(cdp), "1440x900/light/下载列表", failures, expect_dialog=False)
        kpi_labels = cdp.eval("[...document.querySelectorAll('.gs-kpi-label')].map((el) => el.textContent.trim())")
        if kpi_labels != ["下载中", "排队中", "总速率", "活跃任务"]:
            failures.append(f"[下载列表] unexpected KPI labels: {kpi_labels}")
        tab_labels = cdp.eval("[...document.querySelectorAll('.gs-tabs [role=\"tab\"]')].map((el) => el.textContent.trim())")
        if tab_labels != ["下载中", "排队中", "已暂停", "近期完成"]:
            failures.append(f"[下载列表] unexpected tab labels: {tab_labels}")

        _click_text(cdp, "排队中")
        _wait_until(
            cdp,
            "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '排队中' && document.body.textContent.includes('next.puf')",
        )
        _click_text(cdp, "已暂停")
        _wait_until(
            cdp,
            "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '已暂停' && document.body.textContent.includes('固件同步')",
        )
        if not cdp.eval(
            "[...document.querySelectorAll('table button')].some((b) => b.textContent.replace(/\\s+/g, ' ').trim() === '继续')"
        ):
            failures.append("[下载列表/已暂停] 继续 button missing")
        _click_text(cdp, "近期完成")
        _wait_until(
            cdp,
            "document.querySelector('[role=\"tab\"][aria-selected=\"true\"]')?.textContent === '近期完成' && document.body.textContent.includes('done.puf')",
        )

        _click_text(cdp, "同步任务")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '同步任务' && document.querySelectorAll('.gs-skeleton').length === 0",
        )
        _wait_until(
            cdp,
            "[...document.querySelectorAll('.gs-status-chip')].some((el) => el.textContent.trim() === '已暂停')",
        )
        if not cdp.eval(
            "[...document.querySelectorAll('tbody button')].some((b) => b.textContent.replace(/\\s+/g, ' ').trim() === '继续')"
        ):
            failures.append("[同步任务] paused row 继续 button missing")

        _click_text_focused(cdp, "新建任务")
        _wait_until(cdp, "!!document.querySelector('[role=\"dialog\"]')")
        time.sleep(0.12)
        collapsed = cdp.eval(
            "(() => { const d = document.querySelector('details.gs-advanced'); const root = document.querySelector('#job-root'); return !!d && !d.open && (!root || !root.checkVisibility()); })()"
        )
        if not collapsed:
            failures.append("[任务抽屉] 高级设置默认应折叠并隐藏目标根目录")
        if not _open_advanced_settings(cdp):
            failures.append("[任务抽屉] 高级设置无法展开")
        time.sleep(0.05)
        root_visible = cdp.eval(
            "(() => { const root = document.querySelector('#job-root'); return !!root && root.checkVisibility(); })()"
        )
        if not root_visible:
            failures.append("[任务抽屉] 展开高级设置后未见目标根目录")
        preview_initial = cdp.eval("document.querySelector('.gs-path-preview-value')?.textContent || ''")
        preview_label = cdp.eval("document.querySelector('.gs-path-preview')?.textContent || ''")
        if not preview_initial.endswith("root") or "实际落盘" not in preview_label:
            failures.append(f"[规则表单] 初始实际落盘预览异常: {preview_initial!r}")
        _type_with_focus_probe(
            cdp,
            'input[id^="rule-subdir-"]',
            "快思聪/firmware/rmc4",
            "任务抽屉/本地子目录",
            failures,
        )
        preview_sub = cdp.eval("document.querySelector('.gs-path-preview-value')?.textContent || ''")
        if not all(part in preview_sub for part in ("快思聪", "firmware", "rmc4")):
            failures.append(f"[规则表单] 实际落盘预览未实时更新: {preview_sub!r}")
        _type_with_focus_probe(cdp, "#job-root", "/outside/root", "任务抽屉/目标根目录", failures)
        danger = cdp.eval(
            "(() => { const box = document.querySelector('.gs-path-preview'); return { text: box ? box.textContent : '', danger: !!document.querySelector('.gs-path-preview--danger'), role: box ? box.getAttribute('role') : null }; })()"
        )
        if not danger["danger"] or "越界" not in danger["text"]:
            failures.append(f"[规则表单] 容器越界路径未给出危险提示: {danger}")
        time.sleep(0.08)
        cdp.drain()
        _assert_audit(_audit(cdp), "1440x900/light/任务抽屉-路径预览", failures, expect_dialog=True)

        _send_key(cdp, "Escape", "Escape", 27)
        _wait_until(cdp, "!document.querySelector('[role=\"dialog\"]')")
        cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True},
        )
        _click_text(cdp, "下载列表")
        _wait_until(
            cdp,
            "document.querySelector('h1')?.textContent === '下载列表' && document.querySelectorAll('.gs-kpi-cell').length === 4 && document.body.textContent.includes('fw.puf')",
        )
        time.sleep(0.12)
        cdp.drain()
        _assert_audit(_audit(cdp), "390x844/light/下载列表", failures, expect_dialog=False)

        cdp.drain()
        for err in cdp.errors():
            failures.append(f"[下载列表/console] {err}")
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        if edge is not None:
            try:
                edge.terminate()
                edge.wait(timeout=5)
            except Exception:
                try:
                    edge.kill()
                except Exception:
                    pass
        shutil.rmtree(profile_dir, ignore_errors=True)
        try:
            server.should_exit = True
            thread.join(timeout=8)
        except Exception:
            pass

    assert not failures, "Transfers and path preview failures:\n" + "\n".join(failures[:40])
