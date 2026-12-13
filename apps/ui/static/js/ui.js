"use strict";

/* ==========================================================================
 * Safe GFM Markdown Renderer (Zero-dependency, XSS-safe, Citation-preserving)
 * ========================================================================== */
const MD_CITE_START = "\uE000";
const MD_CITE_END = "\uE001";
const MD_ROW_CITE = "\uE002";

function escapeMdHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isSafeMdUrl(url) {
  const u = String(url ?? "").trim();
  return /^(?:https?:\/\/|mailto:|\/(?!\/)|#)/i.test(u);
}

function formatMdEmphasis(escapedText) {
  return escapedText
    .replace(/\*\*\*([^\s*](?:(?!\*\*\*)[\s\S])*?[^\s*]|\S)\*\*\*/g, "<strong><em>$1</em></strong>")
    .replace(/\*\*([^\s*](?:(?!\*\*)[\s\S])*?[^\s*]|[^\s*])\*\*/g, "<strong>$1</strong>")
    .replace(/(?<![A-Za-z0-9_])__([^\s_](?:[^_]*[^\s_])?)__(?![A-Za-z0-9_])/g, "<strong>$1</strong>")
    .replace(/\*([^\s*](?:[^*]*[^\s*])?)\*/g, "<em>$1</em>")
    .replace(/(?<![A-Za-z0-9_])_([^\s_](?:[^_]*[^\s_])?)_(?![A-Za-z0-9_])/g, "<em>$1</em>")
    .replace(/~~([^\s~](?:[^~]*[^\s~])?)~~/g, "<del>$1</del>");
}

function renderMdInline(raw) {
  const codes = [];
  const escapedChars = [];
  const links = [];

  // 1. Extract inline code spans first (double and single backticks)
  let text = String(raw ?? "").replace(/``([\s\S]+?)``|`([^`\n]+?)`/g, (_, dbl, sgl) => {
    const idx = codes.length;
    codes.push(`<code class="md-inline-code">${escapeMdHtml((dbl ?? sgl).trim())}</code>`);
    return `\uE010${idx}\uE011`;
  });

  // 2. Escape backslash-escaped markdown punctuation before HTML escaping
  text = text.replace(/\\([\\`*_{}\[\]()#+\-.!|~])/g, (_, ch) => {
    const idx = escapedChars.length;
    escapedChars.push(escapeMdHtml(ch));
    return `\uE012${idx}\uE013`;
  });

  // 3. Escape all HTML (strict XSS defense — no raw HTML passthrough)
  text = escapeMdHtml(text);

  // 4. Images ![alt](url) -> safe <img> placeholder
  text = text.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (full, alt, url) => {
    if (!/^(?:https?:\/\/|\/(?!\/))/i.test(url)) return full;
    const idx = links.length;
    links.push(`<img class="md-img" src="${url}" alt="${alt}" loading="lazy">`);
    return `\uE014${idx}\uE015`;
  });

  // 5. Links [label](url) -> safe <a> placeholder (before emphasis so URLs with _ stay intact)
  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (full, label, url) => {
    if (!isSafeMdUrl(url)) return label;
    const idx = links.length;
    const ext = /^https?:\/\//i.test(url) ? ' target="_blank" rel="noopener noreferrer"' : "";
    links.push(`<a href="${url}"${ext}>${formatMdEmphasis(label)}</a>`);
    return `\uE014${idx}\uE015`;
  });

  // 6. Auto-link bare http(s) URLs
  text = text.replace(/(^|[\s(])(https?:\/\/[^\s<>\uE000-\uE015]+)/g, (_, lead, rawUrl) => {
    let url = rawUrl;
    let trail = "";
    while (/[.,;:!?)]$/.test(url)) {
      trail = url.slice(-1) + trail;
      url = url.slice(0, -1);
    }
    const idx = links.length;
    links.push(`<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
    return `${lead}\uE014${idx}\uE015${trail}`;
  });

  // 7. Bold, italic, strikethrough + safe attribute-less <br>
  text = formatMdEmphasis(text).replace(/&lt;br\s*\/?&gt;/gi, "<br>");

  // 8. Restore placeholders
  text = text.replace(/\uE014(\d+)\uE015/g, (_, i) => links[Number(i)] ?? "");
  text = text.replace(/\uE012(\d+)\uE013/g, (_, i) => escapedChars[Number(i)] ?? "");
  text = text.replace(/\uE010(\d+)\uE011/g, (_, i) => codes[Number(i)] ?? "");
  return text;
}

function splitMdTableRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  const cells = [];
  let cur = "";
  for (let i = 0; i < s.length; i++) {
    if (s[i] === "\\" && s[i + 1] === "|") {
      cur += "|";
      i++;
    } else if (s[i] === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += s[i];
    }
  }
  cells.push(cur.trim());
  return cells;
}

function isMdTableSeparator(line) {
  const trimmed = line.trim();
  if (!trimmed.includes("-")) return false;
  return /^\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?$/.test(trimmed)
    || /^\|\s*:?-{2,}:?\s*\|$/.test(trimmed);
}

function isMdBlockStart(lines, idx) {
  const line = lines[idx];
  if (!line || !line.trim()) return false;
  if (/^\s*(`{3,}|~{3,})/.test(line)) return true;
  if (/^\s*#{1,6}\s+/.test(line)) return true;
  if (/^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(line)) return true;
  if (/^\s*>\s?/.test(line)) return true;
  if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(line)) return true;
  if (line.includes("|") && idx + 1 < lines.length && isMdTableSeparator(lines[idx + 1])) return true;
  return false;
}

function renderMdBlocks(src) {
  let cleaned = String(src ?? "").replace(/\r\n?/g, "\n");
  // Strip accidental leading YAML frontmatter block if present
  cleaned = cleaned.replace(/^---\n(?:[A-Za-z0-9_-]+\s*:[^\n]*\n)+---\n?/, "");
  const lines = cleaned.split("\n");
  const out = [];
  let i = 0;
  let assignedRowCiteId = false;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block (``` or ~~~)
    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)\s*$/);
    if (fenceMatch) {
      const fenceChar = fenceMatch[1][0];
      const fenceLen = fenceMatch[1].length;
      const lang = fenceMatch[2];
      const codeLines = [];
      i++;
      while (i < lines.length) {
        const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
        if (closeRe.test(lines[i])) {
          i++;
          break;
        }
        codeLines.push(lines[i]);
        i++;
      }
      const langAttr = lang ? ` data-lang="${escapeMdHtml(lang)}"` : "";
      out.push(`<pre class="md-pre"${langAttr}><code>${escapeMdHtml(codeLines.join("\n"))}</code></pre>`);
      continue;
    }

    // GFM Table
    const cleanRowLine = line.startsWith(MD_ROW_CITE) ? line.slice(1) : line;
    if (cleanRowLine.includes("|") && i + 1 < lines.length && isMdTableSeparator(lines[i + 1].replace(/^\uE002/, ""))) {
      const headCited = line.startsWith(MD_ROW_CITE);
      const headers = splitMdTableRow(cleanRowLine);
      const sepCells = splitMdTableRow(lines[i + 1].replace(/^\uE002/, ""));
      const aligns = sepCells.map(c => {
        const t = c.trim();
        if (t.startsWith(":") && t.endsWith(":")) return "center";
        if (t.endsWith(":")) return "right";
        return "left";
      });
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|") && !/^\s*(?:>|#{1,6}\s|`{3,}|~{3,})/.test(lines[i])) {
        const rowRaw = lines[i];
        const isCited = rowRaw.startsWith(MD_ROW_CITE);
        bodyRows.push({ cited: isCited, cells: splitMdTableRow(isCited ? rowRaw.slice(1) : rowRaw) });
        i++;
      }
      const thHtml = headers.map((h, idx) => {
        const al = aligns[idx] && aligns[idx] !== "left" ? ` style="text-align:${aligns[idx]}"` : "";
        return `<th${al}>${renderMdInline(h)}</th>`;
      }).join("");
      const headTrAttr = headCited ? ' class="md-citation-row"' : "";
      const tbHtml = bodyRows.map(row => {
        let trAttr = "";
        if (row.cited) {
          if (!assignedRowCiteId) {
            assignedRowCiteId = true;
            trAttr = ' id="ui-citation" class="md-citation-row" tabindex="-1"';
          } else {
            trAttr = ' class="md-citation-row"';
          }
        }
        const tds = headers.map((_, idx) => {
          const al = aligns[idx] && aligns[idx] !== "left" ? ` style="text-align:${aligns[idx]}"` : "";
          return `<td${al}>${renderMdInline(row.cells[idx] ?? "")}</td>`;
        }).join("");
        return `<tr${trAttr}>${tds}</tr>`;
      }).join("");
      out.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr${headTrAttr}>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`);
      continue;
    }

    // ATX Heading (# .. ######)
    const headMatch = line.match(/^\s*(#{1,6})\s+(.+?)(?:\s+#+)?\s*$/);
    if (headMatch) {
      const level = headMatch[1].length;
      out.push(`<h${level}>${renderMdInline(headMatch[2])}</h${level}>`);
      i++;
      continue;
    }

    // Horizontal rule
    if (/^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(line)) {
      out.push('<hr class="md-hr">');
      i++;
      continue;
    }

    // Blockquote
    if (/^\s*>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      out.push(`<blockquote>${renderMdBlocks(qLines.join("\n"))}</blockquote>`);
      continue;
    }

    // Ordered / Unordered / Task Lists (with nested indentation)
    const listMatch = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (listMatch) {
      const stack = [];
      const buf = [];
      const closeTo = targetIndent => {
        while (stack.length && stack[stack.length - 1].indent > targetIndent) {
          buf.push(`</li></${stack.pop().tag}>`);
        }
      };

      while (i < lines.length) {
        const cur = lines[i];
        const m = cur.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if (!m) {
          if (!cur.trim()) {
            // Look ahead: stay in list only if next non-blank line continues a list
            let peek = i + 1;
            while (peek < lines.length && !lines[peek].trim()) peek++;
            if (peek < lines.length && /^(\s*)([-*+]|\d+[.)])\s+/.test(lines[peek])) {
              i++;
              continue;
            }
            break;
          }
          // Continuation line indented inside current list item
          if (stack.length && /^\s{2,}/.test(cur) && !isMdBlockStart(lines, i)) {
            buf.push(`<br>${renderMdInline(cur.trim())}`);
            i++;
            continue;
          }
          break;
        }
        const indent = m[1].replace(/\t/g, "  ").length;
        const tag = /^\d/.test(m[2]) ? "ol" : "ul";
        let itemBody = m[3];
        let liClass = "";
        const taskMatch = itemBody.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskMatch) {
          const checked = taskMatch[1].toLowerCase() === "x" ? " checked" : "";
          liClass = ' class="md-task-item"';
          itemBody = `<input type="checkbox" disabled${checked}> <span>${renderMdInline(taskMatch[2])}</span>`;
        } else {
          itemBody = renderMdInline(itemBody);
        }

        if (!stack.length) {
          stack.push({ tag, indent });
          buf.push(`<${tag}><li${liClass}>${itemBody}`);
        } else if (indent > stack[stack.length - 1].indent) {
          stack.push({ tag, indent });
          buf.push(`<${tag}><li${liClass}>${itemBody}`);
        } else {
          closeTo(indent);
          if (stack.length && stack[stack.length - 1].tag !== tag) {
            buf.push(`</li></${stack.pop().tag}><${tag}><li${liClass}>${itemBody}`);
            stack.push({ tag, indent });
          } else if (stack.length) {
            buf.push(`</li><li${liClass}>${itemBody}`);
          } else {
            stack.push({ tag, indent });
            buf.push(`<${tag}><li${liClass}>${itemBody}`);
          }
        }
        i++;
      }
      while (stack.length) {
        buf.push(`</li></${stack.pop().tag}>`);
      }
      out.push(buf.join(""));
      continue;
    }

    // Paragraph (join consecutive non-block lines with <br>)
    const paraLines = [];
    while (i < lines.length && lines[i].trim() && !isMdBlockStart(lines, i)) {
      paraLines.push(renderMdInline(lines[i]));
      i++;
    }
    if (paraLines.length) {
      out.push(`<p>${paraLines.join("<br>")}</p>`);
    }
  }

  return out.join("\n");
}

function finalizeCitationHtml(html) {
  return html
    .replaceAll(MD_CITE_START, '<mark id="ui-citation" tabindex="-1">')
    .replaceAll(MD_CITE_END, "</mark>");
}

function renderMarkdownWithCitation(before, cited, after) {
  if (!cited) return renderMdBlocks(before + after);

  // Case 1: Multi-line cited chunk
  if (cited.includes("\n")) {
    const citedLines = cited.split("\n");
    const looksLikeTableRowsOnly =
      citedLines.every(l => !l.trim() || l.includes("|"))
      && !(citedLines.length >= 2 && isMdTableSeparator(citedLines[1]))
      && before.trimEnd().split("\n").slice(-1)[0]?.includes("|");
    if (looksLikeTableRowsOnly) {
      const markedRows = citedLines.map(l => (l.trim() ? MD_ROW_CITE + l : l)).join("\n");
      return finalizeCitationHtml(renderMdBlocks(before + markedRows + after));
    }
    const preHtml = before.trim() ? renderMdBlocks(before) : "";
    const citeHtml = `<div id="ui-citation" class="md-citation-block" tabindex="-1">${renderMdBlocks(cited)}</div>`;
    const postHtml = after.trim() ? renderMdBlocks(after) : "";
    return [preHtml, citeHtml, postHtml].filter(Boolean).join("\n");
  }

  // Case 2: Single-line table row citation
  const atLineStart = !before || before.endsWith("\n");
  const atLineEnd = !after || after.startsWith("\n");
  if (atLineStart && atLineEnd && cited.trim().startsWith("|") && cited.trim().endsWith("|")) {
    return finalizeCitationHtml(renderMdBlocks(`${before}${MD_ROW_CITE}${cited}${after}`));
  }

  // Case 3: Single-line heading / list / blockquote — keep block prefix outside sentinels
  if (atLineStart) {
    const prefixMatch = cited.match(/^(\s*(?:#{1,6}|[-*+]|\d+[.)]|>)\s+)(.+)$/);
    if (prefixMatch) {
      const combined = `${before}${prefixMatch[1]}${MD_CITE_START}${prefixMatch[2]}${MD_CITE_END}${after}`;
      return finalizeCitationHtml(renderMdBlocks(combined));
    }
  }

  // Case 4: Standard inline citation span inside any paragraph/list/table cell
  return finalizeCitationHtml(renderMdBlocks(`${before}${MD_CITE_START}${cited}${MD_CITE_END}${after}`));
}

function hydrateMarkdown(root) {
  if (!root || !root.querySelectorAll) return;
  const targets = root.matches && root.matches("[data-markdown]")
    ? [root]
    : Array.from(root.querySelectorAll("[data-markdown]"));

  for (const el of targets) {
    if (el.dataset.mdRendered === "true") continue;
    const mode = el.dataset.markdown || "block";
    const citeEl = el.querySelector("#ui-citation");

    if (citeEl) {
      let before = "";
      let cited = "";
      let after = "";
      let seen = false;
      for (const node of el.childNodes) {
        if (node === citeEl) {
          cited = node.textContent || "";
          seen = true;
        } else if (!seen) {
          before += node.textContent || "";
        } else {
          after += node.textContent || "";
        }
      }
      el.innerHTML = renderMarkdownWithCitation(before, cited, after);
    } else {
      const raw = el.textContent || "";
      if (mode === "inline") {
        const hasBlockSyntax = /\n\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>\s|```|\|)/.test(raw);
        if (hasBlockSyntax) {
          el.classList.add("md-body", "md-compact", "md-inline-block");
          el.innerHTML = renderMdBlocks(raw);
        } else {
          el.innerHTML = raw.replace(/\r\n?/g, "\n").split("\n").map(renderMdInline).join("<br>");
        }
      } else {
        el.innerHTML = renderMdBlocks(raw);
      }
    }
    el.dataset.mdRendered = "true";
    el.classList.add("is-md-rendered");
  }
}

/* Auto-generated Document Table of Contents (Screen 11) */
function buildDocToc(root) {
  const scope = root && root.querySelector ? root : document;
  const tocEl = scope.querySelector("#doc-toc-list");
  const bodyEl = scope.querySelector(".ui-document-body");
  if (!tocEl || !bodyEl) return;
  const items = [];
  if (bodyEl.querySelector("#ui-citation")) {
    items.push('<a class="toc-link is-cite" href="#ui-citation">★ AI 인용 위치로 이동</a>');
  }
  const headings = bodyEl.querySelectorAll("h1, h2, h3");
  headings.forEach((h, idx) => {
    const id = h.id || `doc-sec-${idx}`;
    h.id = id;
    const indent = h.tagName === "H3" ? " is-indent" : "";
    items.push(`<a class="toc-link${indent}" href="#${escapeMdHtml(id)}">${escapeMdHtml(h.textContent.trim())}</a>`);
  });
  tocEl.innerHTML = items.length
    ? items.join("")
    : '<span class="small">본문 내 구분 조항이 없습니다.</span>';
}

/* Keep anonymous history in this page and signed-in history under the session's user ID. */
const uuidPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const recentSidebar = document.querySelector('[data-recent-history="true"]');
const recentEmpty = recentSidebar?.firstElementChild;
const recentAccount = recentSidebar?.dataset.recentAccountId;
const recentKey = uuidPattern.test(recentAccount || "") ? `upmutok.recent.v2:${recentAccount.toLowerCase()}` : null;
let anonymousRecent = [];
let recentActive = true;
try { localStorage.removeItem("upmutok.recent.v1"); } catch {}

function readRecentItems() {
  if (recentAccount === undefined) return anonymousRecent;
  if (!recentKey) return [];
  try {
    const parsed = JSON.parse(localStorage.getItem(recentKey) || "[]");
    return Array.isArray(parsed)
      ? parsed.filter(item => typeof item?.label === "string" && typeof item?.query === "string").slice(0, 3)
      : [];
  } catch { return []; }
}
function renderRecentSidebar() {
  if (!recentSidebar || !recentActive) return;
  const items = readRecentItems();
  if (!items.length) {
    recentSidebar.replaceChildren(recentEmpty);
    return;
  }
  recentSidebar.innerHTML = items.map(item => `
    <button type="button" class="sidebar-recent-item" data-recent-query="${escapeMdHtml(item.query || item.label)}">
      <svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 15"/></svg>
      <span>${escapeMdHtml(item.label)}</span>
    </button>`).join("");
}
function pushRecentItem(label, query) {
  if (!recentSidebar || !recentActive) return;
  const clean = String(label || "").trim();
  if (!clean) return;
  const searchText = String(query || clean).trim();
  const items = readRecentItems().filter(item => item.query !== searchText);
  items.unshift({ label: clean.slice(0, 48), query: searchText });
  if (recentKey) {
    try { localStorage.setItem(recentKey, JSON.stringify(items.slice(0, 3))); } catch {}
  } else if (recentAccount === undefined) {
    anonymousRecent = items.slice(0, 3);
  }
  renderRecentSidebar();
}

function clearRecentView() {
  recentActive = false;
  anonymousRecent = [];
  recentSidebar?.replaceChildren();
}

renderRecentSidebar();
const sessionChanges = "BroadcastChannel" in window ? new BroadcastChannel("upmutok.session-change") : null;
sessionChanges?.addEventListener("message", () => {
  clearRecentView();
  location.reload();
});
if (recentSidebar) {
  window.addEventListener("pagehide", clearRecentView);
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
}

/* HTMX Fragment Swap & Citation Focus */
document.addEventListener("htmx:beforeSwap", event => {
  if (event.detail.xhr.getResponseHeader("X-Upmutok-Fragment") === "true") {
    event.detail.shouldSwap = true;
  }
});

document.addEventListener("htmx:afterSwap", event => {
  hydrateMarkdown(event.detail.target);
  buildDocToc(event.detail.target);
  const citation = event.detail.target.querySelector("#ui-citation");
  if (citation) {
    citation.focus();
    citation.scrollIntoView?.({ behavior: "smooth", block: "center" });
  }
  if (event.detail.target.id === "ui-result") {
    const defaultDocs = document.getElementById("guest-default-docs");
    if (defaultDocs) defaultDocs.hidden = true;
    const staticViewer = document.getElementById("guest-static-viewer");
    if (staticViewer) staticViewer.hidden = true;
    const popularDocs = document.getElementById("presearch-popular-docs");
    if (popularDocs) popularDocs.hidden = true;
    const deskHome = document.getElementById("question-desk-home");
    if (deskHome?.classList.contains("presearch-stage")) deskHome.classList.add("is-compact");
    const viewer = event.detail.target.querySelector("[data-doc-viewer-title]");
    if (viewer) pushRecentItem(viewer.dataset.docViewerTitle, viewer.dataset.docViewerTitle);
  }
});

function showRequestError(event) {
  const target = document.querySelector("#ui-result") || document.querySelector("#gw-widget-result");
  if (!target || event.detail.xhr?.getResponseHeader("X-Upmutok-Fragment") === "true") return;
  const notice = document.createElement("p");
  notice.className = "state-note";
  notice.setAttribute("role", "alert");
  notice.textContent = event.detail.xhr?.status === 413
    ? "입력한 내용이 너무 깁니다."
    : "요청을 처리하지 못했습니다. 잠시 뒤 다시 시도해 주세요.";
  const staticViewerEl = document.getElementById("guest-static-viewer");
  if (staticViewerEl) staticViewerEl.hidden = true;
  target.replaceChildren(notice);
}

document.addEventListener("htmx:responseError", showRequestError);
document.addEventListener("htmx:sendError", showRequestError);
hydrateMarkdown(document);
buildDocToc(document);
document.querySelector("#ui-citation")?.focus();

/* Collapsible Left Sidebar (236px <-> 58px Rail) */
const sidebar = document.querySelector("#app-sidebar");
const sidebarToggle = document.querySelector("#sidebar-toggle");
if (sidebar && sidebarToggle) {
  if (localStorage.getItem("upmutok.sidebar.collapsed") === "true") {
    sidebar.classList.add("is-collapsed");
    sidebarToggle.setAttribute("aria-expanded", "false");
  }
  sidebarToggle.addEventListener("click", () => {
    const collapsed = sidebar.classList.toggle("is-collapsed");
    sidebarToggle.setAttribute("aria-expanded", String(!collapsed));
    localStorage.setItem("upmutok.sidebar.collapsed", String(collapsed));
  });
}

/* Sidebar Collapsible Parent Tabs (expand/collapse sub-tabs downwards on click) */
document.querySelectorAll("[data-nav-toggle]").forEach(btn => {
  const group = btn.closest(".nav-group");
  const sublist = group?.querySelector(".nav-sublist");
  if (group && sublist) {
    const initiallyOpen = group.classList.contains("is-open");
    sublist.hidden = !initiallyOpen;
    btn.setAttribute("aria-expanded", String(initiallyOpen));
  }
  btn.addEventListener("click", () => {
    if (!group) return;
    if (sidebar && sidebar.classList.contains("is-collapsed")) {
      sidebar.classList.remove("is-collapsed");
      sidebarToggle?.setAttribute("aria-expanded", "true");
      localStorage.setItem("upmutok.sidebar.collapsed", "false");
      group.classList.add("is-open");
      if (sublist) sublist.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      return;
    }
    const opened = group.classList.toggle("is-open");
    if (sublist) sublist.hidden = !opened;
    btn.setAttribute("aria-expanded", String(opened));
  });
});

/* Account Menu Popover & Profile Modal */
const userCardBtn = document.querySelector("#user-card-btn");
const accountPopover = document.querySelector("#account-popover");
const openProfileBtn = document.querySelector("#open-profile-modal");
const profileModal = document.querySelector("#profile-modal");

if (userCardBtn && accountPopover) {
  userCardBtn.addEventListener("click", event => {
    event.stopPropagation();
    const isHidden = accountPopover.hidden;
    accountPopover.hidden = !isHidden;
    userCardBtn.setAttribute("aria-expanded", String(isHidden));
  });
  document.addEventListener("click", event => {
    if (!accountPopover.hidden && !accountPopover.contains(event.target) && !userCardBtn.contains(event.target)) {
      accountPopover.hidden = true;
      userCardBtn.setAttribute("aria-expanded", "false");
    }
  });
}

if (openProfileBtn && profileModal) {
  openProfileBtn.addEventListener("click", () => {
    if (accountPopover) accountPopover.hidden = true;
    profileModal.hidden = false;
  });
}

/* Generic Modals & Inline Toggles (Modal 02 ACL, Modal 03 Upload, Modal 04 Feedback, Modal 06 Unpublish, Modal 07 Reject) */
const aclState = { owner: "", customDepts: [] };
function renderAclModalState() {
  const form = document.getElementById("acl-modal-form");
  const customBox = document.getElementById("acl-custom-box");
  const chipsEl = document.getElementById("acl-dept-chips");
  const hiddenEl = document.getElementById("acl-hidden-depts");
  if (!form || !hiddenEl) return;
  const mode = form.querySelector('input[name="acl_scope_mode"]:checked')?.value || "all";
  if (customBox) customBox.hidden = mode !== "custom";
  let values = [];
  if (mode === "all") values = ["ALL_EMP"];
  else if (mode === "public") values = ["PUBLIC"];
  else if (mode === "dept") values = [aclState.owner || "ALL_EMP"];
  else values = aclState.customDepts.length ? aclState.customDepts : [aclState.owner || "ALL_EMP"];

  hiddenEl.innerHTML = values.map(v => `<input type="hidden" name="allowed_depts" value="${escapeMdHtml(v)}">`).join("");
  if (chipsEl) {
    chipsEl.innerHTML = aclState.customDepts.map(code => `
      <span class="dept-chip">${escapeMdHtml(code)} <button type="button" data-acl-remove="${escapeMdHtml(code)}" aria-label="제거">×</button></span>`).join("")
      || '<span class="small">상단에서 협업 부서를 추가하세요.</span>';
  }
}

document.getElementById("acl-scope-radios")?.addEventListener("change", renderAclModalState);
document.getElementById("acl-add-dept")?.addEventListener("click", () => {
  const picker = document.getElementById("acl-dept-picker");
  const code = picker?.value;
  if (code && !aclState.customDepts.includes(code)) {
    aclState.customDepts.push(code);
    renderAclModalState();
  }
});

document.addEventListener("click", event => {
  const openModalBtn = event.target.closest("[data-open-modal]");
  if (openModalBtn) {
    const m = document.getElementById(openModalBtn.dataset.openModal);
    if (m) m.hidden = false;
    return;
  }
  const closeBtn = event.target.closest("[data-close-modal]");
  if (closeBtn) {
    const modal = document.getElementById(closeBtn.dataset.closeModal);
    if (modal) modal.hidden = true;
    return;
  }
  if (event.target.classList.contains("modal-backdrop")) {
    event.target.hidden = true;
    return;
  }
  const copyBtn = event.target.closest("[data-copy-target]");
  if (copyBtn) {
    const targetEl = document.getElementById(copyBtn.dataset.copyTarget);
    if (targetEl && navigator.clipboard) {
      navigator.clipboard.writeText(targetEl.textContent.trim()).then(() => {
        const orig = copyBtn.textContent;
        copyBtn.textContent = "복사됨 ✓";
        setTimeout(() => { copyBtn.textContent = orig; }, 1400);
      }).catch(() => {});
    }
    return;
  }
  const resetBtn = event.target.closest("[data-desk-reset]");
  if (resetBtn) {
    const uiRes = document.getElementById("ui-result");
    if (uiRes) uiRes.innerHTML = "";
    const threadHist = document.getElementById("desk-thread-history");
    if (threadHist) { threadHist.innerHTML = ""; threadHist.hidden = true; }
    const threadBanner = document.getElementById("desk-thread-banner");
    if (threadBanner) threadBanner.hidden = true;
    const chatScroll = document.getElementById("desk-chat-scroll");
    if (chatScroll) chatScroll.hidden = true;
    const newChatBtn = document.getElementById("desk-new-chat-btn");
    if (newChatBtn) newChatBtn.hidden = true;
    const threadTitle = document.getElementById("desk-thread-title");
    if (threadTitle) { threadTitle.textContent = ""; threadTitle.hidden = true; }
    document.getElementById("content")?.classList.remove("is-chat-active");
    document.body.dataset.deskThreadActive = "false";
    try { sessionStorage.removeItem("upmutok.gw.handoff.v1"); } catch {}
    const pop = document.getElementById("presearch-popular-docs");
    if (pop) pop.hidden = false;
    document.getElementById("question-desk-home")?.classList.remove("is-compact");
    (askPanel && !askPanel.hidden ? questionInput : keywordInput)?.focus();
    return;
  }
  const recentBtn = event.target.closest("[data-recent-query]");
  if (recentBtn) {
    const q = recentBtn.dataset.recentQuery;
    if (keywordInput && keywordInput.form) {
      setDeskMode("search");
      keywordInput.value = q;
      if (window.htmx) window.htmx.trigger(keywordInput.form, "submit");
      else keywordInput.form.requestSubmit();
    } else {
      location.assign("/ui");
    }
    return;
  }
  const toggleBtn = event.target.closest("[data-toggle-target]");
  if (toggleBtn) {
    const el = document.getElementById(toggleBtn.dataset.toggleTarget);
    if (el) el.hidden = !el.hidden;
    return;
  }
  const rmDeptBtn = event.target.closest("[data-acl-remove]");
  if (rmDeptBtn) {
    aclState.customDepts = aclState.customDepts.filter(c => c !== rmDeptBtn.dataset.aclRemove);
    renderAclModalState();
    return;
  }
  const aclBtn = event.target.closest("[data-open-acl]");
  if (aclBtn) {
    const modal = document.getElementById("acl-modal");
    const form = document.getElementById("acl-modal-form");
    if (modal && form) {
      form.action = `/ui/admin/documents/${encodeURIComponent(aclBtn.dataset.openAcl)}/acl`;
      document.getElementById("acl-modal-sub").textContent = `${aclBtn.dataset.docTitle} (${aclBtn.dataset.openAcl})`;
      document.getElementById("acl-modal-next").value = aclBtn.dataset.next || "/ui/admin/documents";
      const secSel = document.getElementById("acl-sec");
      if (secSel && aclBtn.dataset.docSec) secSel.value = aclBtn.dataset.docSec;
      aclState.owner = aclBtn.dataset.docOwner || "";
      const ownerLbl = document.getElementById("acl-owner-label");
      if (ownerLbl) ownerLbl.textContent = aclState.owner ? `(${aclState.owner})` : "";
      const allowed = (aclBtn.dataset.docAllowed || "").split(",").map(s => s.trim()).filter(Boolean);
      let mode = "all";
      aclState.customDepts = [];
      if (allowed.includes("PUBLIC")) mode = "public";
      else if (allowed.includes("ALL_EMP") || allowed.includes("ALL") || !allowed.length) mode = "all";
      else if (allowed.length === 1 && allowed[0] === aclState.owner) mode = "dept";
      else {
        mode = "custom";
        aclState.customDepts = allowed;
      }
      const radio = form.querySelector(`input[name="acl_scope_mode"][value="${mode}"]`);
      if (radio) radio.checked = true;
      renderAclModalState();
      modal.hidden = false;
    }
    return;
  }
  const unpubBtn = event.target.closest("[data-open-unpublish]");
  if (unpubBtn) {
    const modal = document.getElementById("unpublish-modal");
    const form = document.getElementById("unpublish-modal-form");
    if (modal && form) {
      form.action = `/ui/admin/documents/${encodeURIComponent(unpubBtn.dataset.openUnpublish)}/unpublish`;
      document.getElementById("unpublish-modal-sub").textContent = `${unpubBtn.dataset.docTitle} (${unpubBtn.dataset.openUnpublish})`;
      document.getElementById("unpublish-modal-next").value = unpubBtn.dataset.next || "/ui/admin/documents";
      modal.hidden = false;
    }
    return;
  }
  const fbBtn = event.target.closest("[data-open-feedback]");
  if (fbBtn) {
    const modal = document.getElementById("feedback-modal");
    if (modal) {
      const targetEl = document.getElementById("fb-modal-target");
      const qEl = document.getElementById("fb-modal-question");
      const citesEl = document.getElementById("fb-modal-cites");
      const stEl = document.getElementById("fb-modal-status");
      const cmEl = document.getElementById("fb-modal-comment");
      if (targetEl) targetEl.textContent = fbBtn.dataset.fbTarget || "대상 문서";
      if (qEl) qEl.value = fbBtn.dataset.fbQuestion || "AI 답변 오답 신고";
      if (stEl) stEl.innerHTML = "";
      if (cmEl) cmEl.value = "";
      if (citesEl) {
        const cites = (fbBtn.dataset.fbCites || "").split(",").map(s => s.trim()).filter(Boolean);
        citesEl.innerHTML = cites.map(c => `<input type="hidden" name="cited_chunk_ids" value="${escapeMdHtml(c)}">`).join("");
      }
      modal.hidden = false;
    }
    return;
  }
  const fbChip = event.target.closest("[data-fb-kind]");
  if (fbChip) {
    const typeInput = document.getElementById("fb-modal-type");
    if (typeInput) typeInput.value = fbChip.dataset.fbKind;
    document.querySelectorAll("#fb-type-chips [data-fb-kind]").forEach(b => {
      b.classList.toggle("is-accent", b === fbChip);
      b.classList.toggle("is-white", b !== fbChip);
    });
    return;
  }
  const rejBtn = event.target.closest("[data-open-reject]");
  if (rejBtn) {
    const modal = document.getElementById("account-reject-modal");
    const tEl = document.getElementById("reject-modal-target");
    if (tEl) tEl.textContent = `대상: ${rejBtn.dataset.rejectTarget || ""}`;
    if (modal) modal.hidden = false;
    return;
  }
});

/* Modal 03 File Preview */
document.getElementById("upload-modal-file")?.addEventListener("change", event => {
  const file = event.target.files?.[0];
  const box = document.getElementById("upload-modal-preview");
  if (!box) return;
  if (!file) { box.hidden = true; return; }
  document.getElementById("upload-modal-fname").textContent = file.name;
  document.getElementById("upload-modal-fsize").textContent = `${(file.size / 1024).toFixed(1)} KB · 업로드 준비 완료`;
  box.hidden = false;
});

document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    if (accountPopover && !accountPopover.hidden) accountPopover.hidden = true;
    document.querySelectorAll(".modal-backdrop:not([hidden])").forEach(m => { m.hidden = true; });
  }
});

/* Logout Form */
document.querySelector("#ui-logout")?.addEventListener("submit", async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  try {
    const response = await fetch(event.currentTarget.action, {method: "POST"});
    if (response.ok || response.status === 401) {
      clearRecentView();
      sessionChanges?.postMessage("changed");
      try {
        sessionStorage.removeItem("upmutok.login_id");
        sessionStorage.removeItem("upmutok.settings.reauth");
      } catch {}
      location.assign("/login");
    }
    else showRequestError({detail: {}});
  } catch {
    showRequestError({detail: {}});
  } finally {
    button.disabled = false;
  }
});

/* Unified Omnibar Mode Switch (Default = 검색, Tab key -> AI 질문!) */
const searchPanel = document.querySelector("#desk-search-panel");
const askPanel = document.querySelector("#desk-ask-panel");
const keywordInput = document.querySelector("#desk-keyword");
const questionInput = document.querySelector("#desk-question");

function setDeskMode(mode, {focus = false} = {}) {
  if (!searchPanel || !askPanel || !questionInput) return;
  const isAsk = mode === "ask";
  if (isAsk && keywordInput && questionInput && keywordInput.value && !questionInput.value) {
    questionInput.value = keywordInput.value;
  } else if (!isAsk && keywordInput && questionInput && questionInput.value && !keywordInput.value) {
    keywordInput.value = questionInput.value;
  }
  searchPanel.hidden = isAsk;
  askPanel.hidden = !isAsk;
  document.querySelectorAll(".desk-modes button[data-mode]").forEach(btn => {
    const active = btn.dataset.mode === mode;
    btn.setAttribute("aria-pressed", String(active));
  });
  if (focus) {
    (isAsk ? questionInput : keywordInput)?.focus();
  }
}

document.querySelectorAll(".desk-modes button[data-mode]").forEach(btn => {
  btn.addEventListener("click", () => setDeskMode(btn.dataset.mode, {focus: true}));
});

[keywordInput, questionInput].filter(Boolean).forEach(input => {
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && (event.isComposing || event.keyCode === 229)) {
      event.preventDefault();
      return;
    }
    if (event.key === "Tab" && !event.shiftKey && !event.ctrlKey && !event.metaKey && questionInput) {
      event.preventDefault();
      setDeskMode(input === keywordInput ? "ask" : "search", {focus: true});
    }
  });
});

document.querySelectorAll("[data-quick-query]").forEach(btn => {
  btn.addEventListener("click", () => {
    const q = btn.dataset.quickQuery;
    const submitForm = form => {
      if (!form) return;
      if (window.htmx) window.htmx.trigger(form, "submit");
      else form.requestSubmit();
    };
    if (askPanel && !askPanel.hidden && questionInput) {
      questionInput.value = q;
      submitForm(questionInput.form);
    } else if (keywordInput) {
      keywordInput.value = q;
      submitForm(keywordInput.form);
    }
  });
});

/* My Department Only 1-Click Toggle + Record Recent Searches */
const myDeptBtn = document.getElementById("my-dept-only-btn");
const deskDeptSel = document.getElementById("desk-dept-select");
if (myDeptBtn && deskDeptSel) {
  const myDeptCode = myDeptBtn.dataset.myDept;
  const syncDeptToggle = () => {
    const active = deskDeptSel.value === myDeptCode;
    myDeptBtn.classList.toggle("is-active", active);
    myDeptBtn.setAttribute("aria-pressed", String(active));
  };
  myDeptBtn.addEventListener("click", () => {
    deskDeptSel.value = deskDeptSel.value === myDeptCode ? "" : myDeptCode;
    syncDeptToggle();
  });
  deskDeptSel.addEventListener("change", syncDeptToggle);
  syncDeptToggle();
}
document.getElementById("desk-search-form")?.addEventListener("submit", () => {
  if (keywordInput?.value.trim()) pushRecentItem(keywordInput.value.trim(), keywordInput.value.trim());
});
document.getElementById("desk-qa-form")?.addEventListener("submit", () => {
  if (questionInput?.value.trim()) pushRecentItem(questionInput.value.trim(), questionInput.value.trim());
});

/* Scoped Q&A & Suggested Questions */
const qaForm = document.querySelector("#desk-qa-form");
if (qaForm) {
  const documentInput = qaForm.elements.doc_ids;
  const scope = document.querySelector("#desk-qa-scope");
  const scopeTitle = document.querySelector("#desk-qa-scope-title");

  function revealQuestionActions(container) {
    for (const button of container.querySelectorAll("[data-ask-doc], [data-qa-suggestion]")) {
      button.hidden = false;
    }
  }

  revealQuestionActions(document);
  document.addEventListener("htmx:afterSwap", event => revealQuestionActions(event.detail.target));
  document.addEventListener("click", event => {
    const action = event.target.closest("[data-ask-doc], [data-qa-suggestion]");
    if (!action) return;
    if (action.dataset.askDoc) {
      documentInput.value = action.dataset.askDoc;
      scopeTitle.textContent = "선택 문서 · " + action.dataset.docTitle;
      scope.hidden = false;
    } else {
      questionInput.value = action.dataset.qaSuggestion;
    }
    setDeskMode("ask", {focus: true});
  });
  document.querySelector("#desk-qa-scope-clear")?.addEventListener("click", () => {
    documentInput.value = "";
    scope.hidden = true;
    questionInput?.focus();
  });
}

/* Compose Page Tabs (직접 작성 vs 파일로 등록) & Obsidian-Style Real-Time Live Editor */
const composeKind = document.getElementById("compose-submit-kind");
const composeDirect = document.getElementById("compose-direct-panel");
const composeFile = document.getElementById("compose-file-panel");
const composeEditorShell = document.getElementById("compose-editor-shell");
const obsidianHost = document.getElementById("obsidian-editor");
const docTitle = document.getElementById("doc-title");
const docBodyInput = document.getElementById("doc-body");
const docBodyPreview = document.getElementById("doc-body-preview");
const composeStatsEl = document.getElementById("compose-editor-stats");
const docFile = document.getElementById("doc-file-input");

const composeEditorApi = (() => {
  if (!docBodyInput || !docBodyPreview) return null;

  let mode = obsidianHost ? "live" : "edit";
  let blocks = [{ type: "blank", raw: "" }];
  let activeIdx = 0;
  let activeTextarea = null;
  let activeMirrorEl = null;
  let activeMirrorBody = null;
  let activeBlockWrap = null;
  let pendingAutosave = null;

  function scheduleAutosave() {
    if (typeof scheduleDraftAutosave === "function") scheduleDraftAutosave();
  }

  function updateStats(rawText) {
    if (!composeStatsEl) return;
    const normalized = String(rawText || "").replace(/\r\n?/g, "\n");
    const chars = normalized.length;
    const lines = chars ? normalized.split("\n").length : 0;
    composeStatsEl.textContent = `${lines}줄 · ${chars}자`;
  }

  function renderPreviewPane() {
    const raw = docBodyInput.value.trim();
    docBodyPreview.innerHTML = raw
      ? renderMdBlocks(raw)
      : '<p class="small">작성된 본문이 없습니다. 좌측에서 내용을 입력하면 실시간으로 반영됩니다.</p>';
  }

  /* Lossless block parser: blocks.map(b => b.raw).join("\n") === normalized src */
  function parseLiveBlocks(src) {
    const normalized = String(src ?? "").replace(/\r\n?/g, "\n");
    const lines = normalized.split("\n");
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      const fenceMatch = line.match(/^\s*(`{3,}|~{3,})/);
      if (fenceMatch) {
        const start = i;
        const fenceChar = fenceMatch[1][0];
        const fenceLen = fenceMatch[1].length;
        const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
        i++;
        while (i < lines.length) {
          const isClose = closeRe.test(lines[i]);
          i++;
          if (isClose) break;
        }
        out.push({ type: "code", raw: lines.slice(start, i).join("\n") });
        continue;
      }

      if (line.includes("|") && i + 1 < lines.length && isMdTableSeparator(lines[i + 1])) {
        const start = i;
        i += 2;
        while (
          i < lines.length
          && lines[i].trim()
          && lines[i].includes("|")
          && !/^\s*(?:>|#{1,6}\s|`{3,}|~{3,})/.test(lines[i])
        ) {
          i++;
        }
        out.push({ type: "table", raw: lines.slice(start, i).join("\n") });
        continue;
      }

      if (/^\s*>\s?/.test(line)) {
        const start = i;
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) i++;
        out.push({ type: "quote", raw: lines.slice(start, i).join("\n") });
        continue;
      }

      if (!line.trim()) {
        out.push({ type: "blank", raw: line });
        i++;
        continue;
      }

      if (/^\s*#{1,6}\s+/.test(line)) {
        out.push({ type: "heading", raw: line });
        i++;
        continue;
      }

      if (/^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(line)) {
        out.push({ type: "hr", raw: line });
        i++;
        continue;
      }

      if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(line)) {
        out.push({ type: "list", raw: line });
        i++;
        continue;
      }

      out.push({ type: "paragraph", raw: line });
      i++;
    }

    return out.length ? out : [{ type: "blank", raw: "" }];
  }

  function detectBlockKind(raw, blockType) {
    if (blockType === "code" || /^\s*(`{3,}|~{3,})/.test(raw)) return "code";
    if (blockType === "table" || (raw.includes("\n") && raw.includes("|") && raw.split("\n").some(isMdTableSeparator))) return "table";
    if (blockType === "quote" || /^\s*>\s?/.test(raw)) return "quote";
    const hm = raw.match(/^\s*(#{1,6})\s+/);
    if (hm) return `h${Math.min(hm[1].length, 4)}`;
    if (/^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(raw)) return "hr";
    if (/^\s*(?:[-*+])\s+\[([ xX])\]\s+/.test(raw)) return "task";
    if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(raw)) return "list";
    return "paragraph";
  }

  function hasLiveMirrorSyntax(raw, kind) {
    if (!raw || !raw.trim()) return false;
    if (kind === "table" || kind === "code" || kind === "hr" || kind === "task") return true;
    return /\*\*[^\s*][\s\S]*?\*\*|__[^\s_][^_]*?__|(?<!\*)\*[^\s*][^*]*?\*(?!\*)|~~[^\s~][^~]*?~~|`[^`\n]+?`|\[[^\]]+\]\([^)\s]+\)|!\[[^\]]*\]\([^)\s]+\)/.test(raw);
  }

  function renderSingleBlockHtml(block, idx) {
    const raw = block.raw || "";
    if (!raw.trim()) {
      return '<div class="ob-blank-line" aria-hidden="true">&nbsp;</div>';
    }
    const taskMatch = raw.match(/^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$/);
    if (taskMatch && !raw.includes("\n")) {
      const indent = taskMatch[1].replace(/\t/g, "  ").length;
      const checked = taskMatch[2].toLowerCase() === "x";
      return `<div class="ob-task-row${checked ? " is-checked" : ""}" style="padding-left:${indent * 10}px"><input type="checkbox" class="ob-task-check" data-ob-check="${idx}"${checked ? " checked" : ""} aria-label="체크 항목 전환"><span>${renderMdInline(taskMatch[3])}</span></div>`;
    }
    const olMatch = raw.match(/^(\s*)(\d+)[.)]\s+(.*)$/);
    if (olMatch && !raw.includes("\n")) {
      const indent = olMatch[1].replace(/\t/g, "  ").length;
      return `<ol class="ob-list-single" start="${Number(olMatch[2])}" style="margin-left:${indent * 10}px"><li>${renderMdInline(olMatch[3])}</li></ol>`;
    }
    const ulMatch = raw.match(/^(\s*)[-*+]\s+(.*)$/);
    if (ulMatch && !raw.includes("\n")) {
      const indent = ulMatch[1].replace(/\t/g, "  ").length;
      return `<ul class="ob-list-single" style="margin-left:${indent * 10}px"><li>${renderMdInline(ulMatch[2])}</li></ul>`;
    }
    return renderMdBlocks(raw);
  }

  function syncBlocksToTextarea() {
    const serialized = blocks.map(b => b.raw).join("\n");
    docBodyInput.value = serialized;
    updateStats(serialized);
    if (mode === "split" || mode === "preview") renderPreviewPane();
  }

  function autoResize(ta) {
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = `${Math.max(24, ta.scrollHeight)}px`;
  }

  function updateActiveAppearance() {
    if (!activeTextarea || !activeBlockWrap || activeIdx < 0 || !blocks[activeIdx]) return;
    const raw = blocks[activeIdx].raw;
    const kind = detectBlockKind(raw, blocks[activeIdx].type);
    activeTextarea.className = `ob-active-input ob-kind-${kind}`;
    autoResize(activeTextarea);
    if (activeMirrorEl && activeMirrorBody) {
      if (hasLiveMirrorSyntax(raw, kind)) {
        activeMirrorBody.innerHTML = renderSingleBlockHtml(blocks[activeIdx], activeIdx);
        activeMirrorEl.hidden = false;
      } else {
        activeMirrorEl.hidden = true;
        activeMirrorBody.innerHTML = "";
      }
    }
  }

  function renderObsidianBoard({ focusActive = false, caret = "end" } = {}) {
    if (!obsidianHost) return;
    obsidianHost.innerHTML = "";
    activeTextarea = null;
    activeMirrorEl = null;
    activeMirrorBody = null;
    activeBlockWrap = null;

    const isEmptyDoc = blocks.length === 1 && !blocks[0].raw.trim();

    blocks.forEach((block, idx) => {
      const wrap = document.createElement("div");
      wrap.className = "ob-block";
      wrap.dataset.obIdx = String(idx);

      if (idx === activeIdx) {
        wrap.classList.add("is-editing");
        const ta = document.createElement("textarea");
        ta.className = "ob-active-input";
        ta.rows = 1;
        ta.value = block.raw;
        ta.setAttribute("aria-label", `문서 ${idx + 1}번 블록 편집`);
        if (idx === 0 && isEmptyDoc) {
          ta.placeholder = "업무 절차, 기준, 담당자 안내 등을 작성해 주세요. (# 제목, **굵게**, - 목록, - [ ] 체크, | 표 실시간 반영)";
        }

        const mirror = document.createElement("div");
        mirror.className = "ob-live-mirror";
        mirror.hidden = true;
        const mirrorTag = document.createElement("span");
        mirrorTag.className = "ob-live-mirror-tag";
        mirrorTag.textContent = "실시간 반영";
        const mirrorBody = document.createElement("div");
        mirrorBody.className = "ob-live-mirror-body";
        mirror.append(mirrorTag, mirrorBody);

        wrap.append(ta, mirror);
        activeBlockWrap = wrap;
        activeTextarea = ta;
        activeMirrorEl = mirror;
        activeMirrorBody = mirrorBody;

        const onActiveEdit = () => {
          blocks[idx].raw = ta.value;
          syncBlocksToTextarea();
          updateActiveAppearance();
          scheduleAutosave();
        };
        ta.addEventListener("input", onActiveEdit);
        ta.addEventListener("compositionend", onActiveEdit);

        ta.addEventListener("paste", event => {
          const pasted = event.clipboardData?.getData("text/plain") || "";
          if (!pasted.includes("\n")) return;
          event.preventDefault();
          const s = ta.selectionStart ?? ta.value.length;
          const e = ta.selectionEnd ?? ta.value.length;
          const nextRaw = ta.value.slice(0, s) + pasted.replace(/\r\n?/g, "\n") + ta.value.slice(e);
          const beforeText = blocks.slice(0, idx).map(b => b.raw).join("\n");
          const afterText = blocks.slice(idx + 1).map(b => b.raw).join("\n");
          const merged = [beforeText, nextRaw, afterText].filter((_, k) => (k === 0 ? idx > 0 : k === 2 ? idx < blocks.length - 1 : true)).join("\n");
          blocks = parseLiveBlocks(merged);
          activeIdx = Math.min(blocks.length - 1, parseLiveBlocks((idx > 0 ? beforeText + "\n" : "") + nextRaw).length - 1);
          syncBlocksToTextarea();
          renderObsidianBoard({ focusActive: true, caret: "end" });
          scheduleAutosave();
        });

        ta.addEventListener("keydown", event => handleActiveKeydown(event, idx, ta));
      } else {
        if (!block.raw.trim()) {
          wrap.classList.add("is-blank");
        }
        if (idx === 0 && isEmptyDoc) {
          wrap.innerHTML = '<div class="ob-placeholder">업무 절차, 기준, 담당자 안내 등을 작성해 주세요. (# 제목, **굵게**, - 목록, - [ ] 체크, | 표 실시간 반영)</div>';
        } else {
          wrap.innerHTML = renderSingleBlockHtml(block, idx);
        }
      }

      obsidianHost.appendChild(wrap);
    });

    if (activeTextarea) {
      updateActiveAppearance();
      if (focusActive) {
        activeTextarea.focus({ preventScroll: false });
        const len = activeTextarea.value.length;
        const pos = typeof caret === "number"
          ? Math.max(0, Math.min(len, caret))
          : (caret === "start" ? 0 : len);
        activeTextarea.setSelectionRange(pos, pos);
      }
    }
  }

  function applyShortcutWrap(ta, before, after, placeholder) {
    const s = ta.selectionStart ?? ta.value.length;
    const e = ta.selectionEnd ?? ta.value.length;
    const sel = ta.value.slice(s, e);
    const inner = sel || placeholder;
    ta.setRangeText(`${before}${inner}${after}`, s, e, "end");
    if (!sel) {
      ta.setSelectionRange(s + before.length, s + before.length + placeholder.length);
    }
    ta.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function handleActiveKeydown(event, idx, ta) {
    if (event.isComposing || event.keyCode === 229) return;
    const mod = event.metaKey || event.ctrlKey;

    if (mod && event.key.toLowerCase() === "b") {
      event.preventDefault();
      applyShortcutWrap(ta, "**", "**", "강조 내용");
      return;
    }
    if (mod && event.key.toLowerCase() === "i") {
      event.preventDefault();
      applyShortcutWrap(ta, "*", "*", "기울임 내용");
      return;
    }
    if (mod && event.key.toLowerCase() === "k") {
      event.preventDefault();
      const s = ta.selectionStart ?? ta.value.length;
      const e = ta.selectionEnd ?? ta.value.length;
      const sel = ta.value.slice(s, e);
      if (sel) {
        ta.setRangeText(`[${sel}](https://)`, s, e, "end");
        ta.setSelectionRange(s + sel.length + 3, s + sel.length + 11);
      } else {
        ta.setRangeText("[링크 제목](https://)", s, e, "end");
        ta.setSelectionRange(s + 1, s + 6);
      }
      ta.dispatchEvent(new Event("input", { bubbles: true }));
      return;
    }
    if (mod && event.key.toLowerCase() === "e") {
      event.preventDefault();
      applyShortcutWrap(ta, "`", "`", "코드");
      return;
    }

    const block = blocks[idx];
    const val = ta.value;
    const s = ta.selectionStart ?? val.length;
    const e = ta.selectionEnd ?? val.length;
    const isMultiBlock = block.type === "code" || block.type === "table" || block.type === "quote";

    /* Tab / Shift+Tab list indentation */
    if (event.key === "Tab" && !mod) {
      if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(val) && !val.includes("\n")) {
        event.preventDefault();
        if (event.shiftKey) {
          const next = val.replace(/^ {1,2}/, "");
          const delta = val.length - next.length;
          ta.value = next;
          ta.setSelectionRange(Math.max(0, s - delta), Math.max(0, e - delta));
        } else {
          ta.value = "  " + val;
          ta.setSelectionRange(s + 2, e + 2);
        }
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        return;
      }
    }

    /* Enter handling */
    if (event.key === "Enter") {
      if (mod && isMultiBlock) {
        event.preventDefault();
        blocks.splice(idx + 1, 0, { type: "blank", raw: "" });
        activeIdx = idx + 1;
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: 0 });
        return;
      }

      if (block.type === "code") return;

      if (block.type === "table") {
        const atEnd = s === val.length && e === val.length;
        const lines = val.split("\n");
        const lastLine = lines[lines.length - 1] || "";
        if ((atEnd && !lastLine.trim()) || event.shiftKey) {
          event.preventDefault();
          blocks[idx].raw = val.replace(/\n+$/, "");
          blocks.splice(idx + 1, 0, { type: "blank", raw: "" });
          activeIdx = idx + 1;
          syncBlocksToTextarea();
          renderObsidianBoard({ focusActive: true, caret: 0 });
        }
        return;
      }

      if (block.type === "quote") {
        const beforeCaret = val.slice(0, s);
        const curLine = beforeCaret.split("\n").pop() || "";
        if (/^\s*>\s*$/.test(curLine) && s === val.length) {
          event.preventDefault();
          const trimmed = val.replace(/\n?\s*>\s*$/, "");
          if (trimmed) {
            blocks[idx].raw = trimmed;
            blocks.splice(idx + 1, 0, { type: "blank", raw: "" });
            activeIdx = idx + 1;
          } else {
            blocks[idx] = { type: "blank", raw: "" };
          }
          syncBlocksToTextarea();
          renderObsidianBoard({ focusActive: true, caret: 0 });
          return;
        }
        event.preventDefault();
        ta.setRangeText("\n> ", s, e, "end");
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        return;
      }

      /* Single-line block Enter -> auto-expand code fence / table / list or commit & split! */
      event.preventDefault();
      const head = val.slice(0, s);
      const tail = val.slice(e);

      const fenceStart = head.match(/^\s*(`{3,}|~{3,})([A-Za-z0-9_+-]*)\s*$/);
      if (fenceStart && !tail.trim()) {
        const fence = fenceStart[1];
        blocks[idx] = { type: "code", raw: `${head}\n\n${fence}` };
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: head.length + 1 });
        return;
      }

      if (idx > 0 && blocks[idx - 1].raw.includes("|") && !blocks[idx - 1].raw.includes("\n") && isMdTableSeparator(head) && !tail.trim()) {
        const colCount = Math.max(2, splitMdTableRow(blocks[idx - 1].raw).length);
        const blankRow = `| ${Array(colCount).fill("").join(" | ")} |`;
        const mergedRaw = `${blocks[idx - 1].raw}\n${head}\n${blankRow}`;
        blocks.splice(idx - 1, 2, { type: "table", raw: mergedRaw });
        activeIdx = idx - 1;
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: mergedRaw.lastIndexOf("\n") + 3 });
        return;
      }

      const taskEmpty = val.match(/^(\s*[-*+]\s+\[[ xX]\]\s*)$/);
      const listEmpty = val.match(/^(\s*(?:[-*+]|\d+[.)])\s*)$/);
      if ((taskEmpty || listEmpty) && s === val.length) {
        blocks[idx] = { type: "blank", raw: "" };
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: 0 });
        return;
      }

      let nextPrefix = "";
      const taskPrefix = head.match(/^(\s*[-*+]\s+)\[[ xX]\]\s+/);
      const ulPrefix = head.match(/^(\s*[-*+]\s+)/);
      const olPrefix = head.match(/^(\s*)(\d+)([.)]\s+)/);
      if (taskPrefix) nextPrefix = `${taskPrefix[1]}[ ] `;
      else if (ulPrefix) nextPrefix = ulPrefix[1];
      else if (olPrefix) nextPrefix = `${olPrefix[1]}${Number(olPrefix[2]) + 1}${olPrefix[3]}`;

      const headParsed = parseLiveBlocks(head)[0];
      const nextRaw = nextPrefix + tail;
      const tailParsed = parseLiveBlocks(nextRaw)[0];
      blocks.splice(idx, 1, headParsed, tailParsed);
      activeIdx = idx + 1;
      syncBlocksToTextarea();
      renderObsidianBoard({ focusActive: true, caret: nextPrefix.length });
      scheduleAutosave();
      return;
    }

    /* Backspace at index 0 -> merge with previous block */
    if (event.key === "Backspace" && s === 0 && e === 0 && idx > 0) {
      event.preventDefault();
      const prev = blocks[idx - 1];
      if (prev.type === "code" || prev.type === "table" || prev.type === "quote") {
        if (!val) {
          blocks.splice(idx, 1);
          activeIdx = idx - 1;
        } else {
          activeIdx = idx - 1;
        }
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: "end" });
        return;
      }
      if (!prev.raw) {
        blocks.splice(idx - 1, 1);
        activeIdx = idx - 1;
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: 0 });
        return;
      }
      const joinPos = prev.raw.length;
      const merged = prev.raw + val;
      blocks.splice(idx - 1, 2, parseLiveBlocks(merged)[0]);
      activeIdx = idx - 1;
      syncBlocksToTextarea();
      renderObsidianBoard({ focusActive: true, caret: joinPos });
      scheduleAutosave();
      return;
    }

    /* ArrowUp / ArrowDown across blocks */
    const lh = parseFloat(getComputedStyle(ta).lineHeight) || 24;
    if (event.key === "ArrowUp" && !val.slice(0, s).includes("\n") && idx > 0) {
      if (s === 0 || ta.scrollHeight <= lh * 1.75) {
        event.preventDefault();
        commitBlockType(idx);
        activeIdx = idx - 1;
        renderObsidianBoard({ focusActive: true, caret: "end" });
      }
      return;
    }
    if (event.key === "ArrowDown" && !val.slice(e).includes("\n") && idx < blocks.length - 1) {
      if (e === val.length || ta.scrollHeight <= lh * 1.75) {
        event.preventDefault();
        commitBlockType(idx);
        activeIdx = idx + 1;
        renderObsidianBoard({ focusActive: true, caret: "start" });
      }
    }
  }

  function commitBlockType(idx) {
    if (idx < 0 || idx >= blocks.length) return;
    const raw = blocks[idx].raw;
    const reparsed = parseLiveBlocks(raw);
    if (reparsed.length === 1) {
      blocks[idx] = reparsed[0];
    } else {
      blocks.splice(idx, 1, ...reparsed);
    }
  }

  function setMode(nextMode, { initial = false } = {}) {
    if (mode === "live" && activeIdx >= 0) {
      commitBlockType(activeIdx);
      syncBlocksToTextarea();
    }
    mode = nextMode;
    if (composeEditorShell) composeEditorShell.classList.toggle("is-split", mode === "split");
    if (obsidianHost) obsidianHost.hidden = mode !== "live";
    docBodyInput.hidden = mode !== "edit" && mode !== "split";
    docBodyPreview.hidden = mode !== "preview" && mode !== "split";

    if (mode === "live") {
      blocks = parseLiveBlocks(docBodyInput.value);
      activeIdx = blocks.length === 1 && !blocks[0].raw.trim() ? 0 : -1;
      renderObsidianBoard({ focusActive: !initial && activeIdx === 0, caret: "end" });
    } else if (mode === "split" || mode === "preview") {
      renderPreviewPane();
    }

    document.querySelectorAll("[data-compose-preview]").forEach(b => {
      b.classList.toggle("is-active-search", b.dataset.composePreview === mode);
    });
  }

  function applyToolbarFormat(kind) {
    if (mode === "preview") setMode("live");

    if (mode === "live" && obsidianHost) {
      if (activeIdx < 0 || activeIdx >= blocks.length) {
        activeIdx = blocks.length - 1;
        renderObsidianBoard({ focusActive: true, caret: "end" });
      }
      const ta = activeTextarea;
      if (!ta) return;

      const s = ta.selectionStart ?? ta.value.length;
      const e = ta.selectionEnd ?? ta.value.length;
      const sel = ta.value.slice(s, e);
      const curRaw = ta.value;

      if (kind === "bold") {
        applyShortcutWrap(ta, "**", "**", "강조 내용");
        return;
      }
      if (kind === "italic") {
        applyShortcutWrap(ta, "*", "*", "기울임 내용");
        return;
      }
      if (kind === "link") {
        if (sel) {
          ta.setRangeText(`[${sel}](https://)`, s, e, "end");
          ta.setSelectionRange(s + sel.length + 3, s + sel.length + 11);
        } else {
          ta.setRangeText("[링크 제목](https://)", s, e, "end");
          ta.setSelectionRange(s + 1, s + 6);
        }
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        return;
      }

      if (kind === "table") {
        const tblRaw = "| 구분 | 기준 | 비고 |\n| --- | --- | --- |\n| 항목 1 | 내용 입력 | - |";
        if (!curRaw.trim()) {
          blocks[activeIdx] = { type: "table", raw: tblRaw };
        } else {
          commitBlockType(activeIdx);
          blocks.splice(activeIdx + 1, 0, { type: "table", raw: tblRaw });
          activeIdx += 1;
        }
        syncBlocksToTextarea();
        renderObsidianBoard({ focusActive: true, caret: tblRaw.indexOf("항목 1") });
        scheduleAutosave();
        return;
      }

      if (kind === "heading") {
        if (!curRaw.trim()) {
          ta.value = "## 소제목";
          ta.setSelectionRange(3, 6);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        } else if (/^\s*#{1,6}\s+/.test(curRaw)) {
          const m = curRaw.match(/^\s*(#{1,6})\s+(.*)$/);
          const nextLvl = m[1].length >= 3 ? "" : `${m[1]}# `;
          ta.value = `${nextLvl}${m[2]}`;
          ta.setSelectionRange(ta.value.length, ta.value.length);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        } else {
          ta.value = `## ${curRaw}`;
          ta.setSelectionRange(ta.value.length, ta.value.length);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        return;
      }

      if (kind === "list" || kind === "check") {
        const prefix = kind === "check" ? "- [ ] " : "- ";
        const ph = kind === "check" ? "확인 항목 1" : "항목 1";
        if (!curRaw.trim()) {
          ta.value = `${prefix}${ph}`;
          ta.setSelectionRange(prefix.length, prefix.length + ph.length);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        } else {
          commitBlockType(activeIdx);
          blocks.splice(activeIdx + 1, 0, { type: "list", raw: `${prefix}${sel || ph}` });
          activeIdx += 1;
          syncBlocksToTextarea();
          renderObsidianBoard({ focusActive: true, caret: prefix.length });
          if (activeTextarea && !sel) {
            activeTextarea.setSelectionRange(prefix.length, prefix.length + ph.length);
          }
          scheduleAutosave();
        }
        return;
      }
      return;
    }

    /* Split / Raw textarea mode */
    const s = docBodyInput.selectionStart ?? docBodyInput.value.length;
    const e = docBodyInput.selectionEnd ?? docBodyInput.value.length;
    const sel = docBodyInput.value.slice(s, e);
    const map = {
      heading: `\n## ${sel || "소제목"}\n`,
      bold: `**${sel || "강조 내용"}**`,
      italic: `*${sel || "기울임 내용"}*`,
      list: `\n- ${sel || "항목 1"}\n- 항목 2\n`,
      check: `\n- [ ] ${sel || "확인 항목 1"}\n- [ ] 확인 항목 2\n`,
      table: `\n| 구분 | 기준 | 비고 |\n| --- | --- | --- |\n| 항목 1 | 내용 입력 | - |\n`,
      link: `[${sel || "링크 제목"}](https://)`,
    };
    const snippet = map[kind] || "";
    docBodyInput.setRangeText(snippet, s, e, "end");
    docBodyInput.focus();
    docBodyInput.dispatchEvent(new Event("input", { bubbles: true }));
  }

  /* Interactions inside Obsidian Live Preview surface */
  if (obsidianHost) {
    obsidianHost.addEventListener("change", event => {
      const cb = event.target.closest("[data-ob-check]");
      if (!cb) return;
      const idx = Number(cb.dataset.obCheck);
      if (!blocks[idx]) return;
      blocks[idx].raw = cb.checked
        ? blocks[idx].raw.replace(/^(\s*[-*+]\s+)\[ \]/, "$1[x]")
        : blocks[idx].raw.replace(/^(\s*[-*+]\s+)\[[xX]\]/, "$1[ ]");
      syncBlocksToTextarea();
      renderObsidianBoard({ focusActive: false });
      scheduleAutosave();
    });

    obsidianHost.addEventListener("click", event => {
      if (event.target.closest("[data-ob-check]")) return;
      const linkEl = event.target.closest("a[href]");
      if (linkEl && (event.metaKey || event.ctrlKey)) return;
      if (linkEl) event.preventDefault();

      const blockEl = event.target.closest(".ob-block");
      if (blockEl) {
        const idx = Number(blockEl.dataset.obIdx);
        if (idx === activeIdx) return;
        if (activeIdx >= 0) commitBlockType(activeIdx);
        activeIdx = idx;
        renderObsidianBoard({ focusActive: true, caret: "end" });
        return;
      }
      /* Clicked open whitespace below last block -> activate last block or append blank */
      if (activeIdx >= 0) commitBlockType(activeIdx);
      const last = blocks[blocks.length - 1];
      if (last && last.raw.trim()) {
        blocks.push({ type: "blank", raw: "" });
      }
      activeIdx = blocks.length - 1;
      syncBlocksToTextarea();
      renderObsidianBoard({ focusActive: true, caret: "end" });
    });

    function commitAndDeactivate() {
      if (mode !== "live" || activeIdx < 0) return;
      if (blocks.length === 1 && !blocks[0].raw.trim()) return;
      commitBlockType(activeIdx);
      activeIdx = -1;
      syncBlocksToTextarea();
      renderObsidianBoard({ focusActive: false });
    }

    /* Clicking or tabbing outside editor & toolbar commits active block so whole document renders cleanly */
    document.addEventListener("mousedown", event => {
      if (mode !== "live" || activeIdx < 0) return;
      if (obsidianHost.contains(event.target) || event.target.closest(".editor-toolbar")) return;
      commitAndDeactivate();
    });
    obsidianHost.addEventListener("focusout", event => {
      if (mode !== "live" || activeIdx < 0) return;
      const next = event.relatedTarget;
      if (next && (obsidianHost.contains(next) || next.closest?.(".editor-toolbar"))) return;
      if (next) {
        commitAndDeactivate();
        return;
      }
      setTimeout(() => {
        if (mode !== "live" || activeIdx < 0) return;
        const focused = document.activeElement;
        if (focused && (obsidianHost.contains(focused) || focused.closest?.(".editor-toolbar"))) return;
        commitAndDeactivate();
      }, 0);
    });
  }

  /* Keep split preview & stats synced in real time on raw textarea input + scroll sync */
  const onRawEdit = () => {
    updateStats(docBodyInput.value);
    if (mode === "split" || mode === "preview") renderPreviewPane();
  };
  docBodyInput.addEventListener("input", onRawEdit);
  docBodyInput.addEventListener("compositionend", onRawEdit);
  docBodyInput.addEventListener("keydown", event => {
    if (event.isComposing || event.keyCode === 229) return;
    const mod = event.metaKey || event.ctrlKey;
    if (mod && event.key.toLowerCase() === "b") {
      event.preventDefault();
      applyShortcutWrap(docBodyInput, "**", "**", "강조 내용");
    } else if (mod && event.key.toLowerCase() === "i") {
      event.preventDefault();
      applyShortcutWrap(docBodyInput, "*", "*", "기울임 내용");
    }
  });
  docBodyInput.addEventListener("scroll", () => {
    if (mode !== "split") return;
    const maxSrc = docBodyInput.scrollHeight - docBodyInput.clientHeight;
    const maxDst = docBodyPreview.scrollHeight - docBodyPreview.clientHeight;
    if (maxSrc > 0 && maxDst > 0) {
      docBodyPreview.scrollTop = (docBodyInput.scrollTop / maxSrc) * maxDst;
    }
  });

  /* Prevent focus loss when pressing formatting toolbar buttons */
  document.querySelectorAll(".editor-toolbar [data-fmt]").forEach(btn => {
    btn.addEventListener("mousedown", event => event.preventDefault());
  });

  document.querySelectorAll("[data-compose-preview]").forEach(btn => {
    btn.addEventListener("click", () => setMode(btn.dataset.composePreview));
  });

  /* Guarantee latest body is synced into <textarea name="body"> right before submit */
  document.getElementById("doc-compose-form")?.addEventListener("submit", () => {
    if (mode === "live") syncBlocksToTextarea();
  });
  document.getElementById("doc-compose-form")?.addEventListener("htmx:configRequest", event => {
    if (mode === "live") {
      syncBlocksToTextarea();
      if (event.detail?.parameters) event.detail.parameters.body = docBodyInput.value;
    }
  });

  /* Initialize default Obsidian Live Preview mode without stealing focus from Title input */
  if (obsidianHost) {
    obsidianHost.tabIndex = 0;
    obsidianHost.addEventListener("focus", event => {
      if (event.target === obsidianHost && mode === "live" && activeIdx < 0) {
        activeIdx = 0;
        renderObsidianBoard({ focusActive: true, caret: "end" });
      }
    });
  }
  updateStats(docBodyInput.value);
  setMode(obsidianHost ? "live" : "edit", { initial: true });

  return {
    applyToolbarFormat,
    reloadFromTextarea() {
      updateStats(docBodyInput.value);
      if (mode === "live") {
        blocks = parseLiveBlocks(docBodyInput.value);
        activeIdx = blocks.length === 1 && !blocks[0].raw.trim() ? 0 : -1;
        renderObsidianBoard({ focusActive: false });
      } else if (mode === "split" || mode === "preview") {
        renderPreviewPane();
      }
    },
  };
})();

document.querySelectorAll("[data-compose-tab]").forEach(btn => {
  btn.addEventListener("click", () => {
    const isFile = btn.dataset.composeTab === "file";
    if (composeKind) composeKind.value = isFile ? "file" : "compose";
    if (composeDirect) composeDirect.hidden = isFile;
    if (composeFile) composeFile.hidden = !isFile;
    if (docTitle) docTitle.required = !isFile;
    if (docFile) docFile.required = isFile;
    document.querySelectorAll("[data-compose-tab]").forEach(b => {
      b.classList.toggle("is-active-search", b === btn);
    });
  });
});

/* Compose Security Level <-> Allowed Depts Synchronization (C<->ALL_EMP, D<->PUBLIC, B/A<->dept) */
const docSecSelect = document.getElementById("doc-sec");
const docAllowedSelect = document.getElementById("doc-allowed");
const docDeptOwnerSelect = document.getElementById("doc-dept-owner");
if (docSecSelect && docAllowedSelect) {
  const hasOption = (select, val) => Array.from(select.options).some(opt => opt.value === val);
  const pickDeptOption = () => {
    const owner = docDeptOwnerSelect?.value || docAllowedSelect.dataset.ownDept || "";
    if (owner && hasOption(docAllowedSelect, owner)) return owner;
    const deptOpt = Array.from(docAllowedSelect.options).find(opt => opt.value !== "ALL_EMP" && opt.value !== "PUBLIC");
    return deptOpt ? deptOpt.value : "";
  };
  const syncAllowedForSecurity = () => {
    const sec = docSecSelect.value;
    Array.from(docAllowedSelect.options).forEach(opt => {
      if (sec === "C") {
        opt.hidden = opt.value !== "ALL_EMP";
      } else if (sec === "D") {
        opt.hidden = opt.value !== "PUBLIC";
      } else {
        opt.hidden = opt.value === "ALL_EMP" || opt.value === "PUBLIC";
      }
      opt.disabled = opt.hidden;
    });
    if (sec === "C" && hasOption(docAllowedSelect, "ALL_EMP")) {
      docAllowedSelect.value = "ALL_EMP";
    } else if (sec === "D" && hasOption(docAllowedSelect, "PUBLIC")) {
      docAllowedSelect.value = "PUBLIC";
    } else {
      const targetDept = pickDeptOption();
      if (targetDept) docAllowedSelect.value = targetDept;
    }
  };
  const syncSecurityForAllowed = () => {
    const val = docAllowedSelect.value;
    if (val === "ALL_EMP" && hasOption(docSecSelect, "C")) {
      docSecSelect.value = "C";
    } else if (val === "PUBLIC" && hasOption(docSecSelect, "D")) {
      docSecSelect.value = "D";
    } else if (val !== "ALL_EMP" && val !== "PUBLIC" && (docSecSelect.value === "C" || docSecSelect.value === "D")) {
      if (hasOption(docSecSelect, "B")) docSecSelect.value = "B";
      else if (hasOption(docSecSelect, "A")) docSecSelect.value = "A";
    }
    syncAllowedForSecurity();
  };
  docSecSelect.addEventListener("change", syncAllowedForSecurity);
  docAllowedSelect.addEventListener("change", syncSecurityForAllowed);
  docDeptOwnerSelect?.addEventListener("change", () => {
    if (docSecSelect.value === "B" || docSecSelect.value === "A") {
      syncAllowedForSecurity();
    }
  });
  syncAllowedForSecurity();
}

/* Team Member Auto-ID Helper (non-intrusive; stops if user edits ID manually) */
const regName = document.getElementById("reg-name");
const regId = document.getElementById("reg-id");
if (regName && regId) {
  let manuallyEdited = false;
  regId.addEventListener("input", () => { manuallyEdited = true; });
  const SUR = {김:"kim",이:"lee",박:"park",최:"choi",정:"jung",강:"kang",조:"cho",윤:"yoon",장:"jang",임:"lim",한:"han",오:"oh",서:"seo",신:"shin",권:"kwon",황:"hwang",안:"ahn",송:"song",홍:"hong"};
  const GIV = {지민:"jimin",서윤:"seoyun",현우:"hyunwoo",민서:"minseo",도윤:"doyun",지우:"jiwoo",서아:"seoa",민수:"minsu",하은:"haeun",준호:"junho"};
  regName.addEventListener("input", () => {
    if (manuallyEdited) return;
    const v = regName.value.trim();
    if (!v) { regId.value = ""; return; }
    if (/^[a-zA-Z0-9._-]+$/.test(v)) { regId.value = v.toLowerCase(); return; }
    const sur = SUR[v[0]] || "user";
    const giv = GIV[v.slice(1)] || ("member" + ((v.charCodeAt(v.length - 1) % 89) + 10));
    regId.value = `${giv}.${sur}`;
  });
}

/* Compose Formatting Toolbar, Canonical Local Drafts (Zero-Duplication) & Screen 13 (My Documents) */
const uploadArea = document.getElementById("upload-job-area");
const composeAccountId = uploadArea?.dataset.accountId;
const composeOwner = uuidPattern.test(composeAccountId || "") ? composeAccountId.toLowerCase() : null;
const DRAFTS_KEY = composeOwner && `upmutok.drafts.v2:${composeOwner}`;
const ACTIVE_DRAFT_KEY = composeOwner && `upmutok.active_draft.v2:${composeOwner}`;
const PENDING_JOB_KEY = composeOwner && `upmutok.ingestion:${composeOwner}`;

function rememberUpload() {
  if (!PENDING_JOB_KEY) return;
  const card = uploadArea.querySelector("#upload-job-card");
  try {
    const previous = sessionStorage.getItem(PENDING_JOB_KEY);
    if (uploadArea.dataset.forgetJob === previous || (card?.dataset.jobId === previous && card.dataset.jobFinal === "true")) {
      sessionStorage.removeItem(PENDING_JOB_KEY);
    } else if (card?.dataset.jobFinal === "false" && uuidPattern.test(card.dataset.jobId)) {
      sessionStorage.setItem(PENDING_JOB_KEY, card.dataset.jobId);
    }
  } catch {}
}

if (PENDING_JOB_KEY) {
  rememberUpload();
  try {
    const id = sessionStorage.getItem(PENDING_JOB_KEY);
    const target = new URL(location.href);
    if (!target.searchParams.has("job_id") && target.searchParams.get("tab") !== "my" && uuidPattern.test(id || "")) {
      target.searchParams.set("job_id", id);
      location.replace(target);
    }
  } catch {}
  document.addEventListener("htmx:afterSwap", rememberUpload);
  document.addEventListener("htmx:responseError", event => {
    const card = event.detail.elt?.closest("#upload-job-card");
    if (!card || ![403, 404].includes(event.detail.xhr.status)) return;
    try { sessionStorage.removeItem(PENDING_JOB_KEY); } catch {}
    const notice = document.createElement("p");
    notice.className = "callout is-warning";
    notice.setAttribute("role", "status");
    notice.textContent = "이 작업을 조회할 수 없습니다.";
    card.replaceWith(notice);
  });
  window.addEventListener("pagehide", () => uploadArea.replaceChildren());
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
}
const DOC_TYPE_LABELS = {
  ojt_guide: "업무 가이드 · OJT",
  official_policy: "공식 사규",
  standard_template: "표준 양식",
  benchmark_reference: "외부 참고 사례",
};

function computeDraftKey({ docId = "", title = "" } = {}) {
  const cleanDocId = String(docId || "").trim().toUpperCase();
  if (cleanDocId) return `doc:${cleanDocId}`;
  const cleanTitle = String(title || "").trim().toLowerCase().replace(/\s+/g, " ");
  if (cleanTitle && cleanTitle !== "(제목 없음)") return `title:${cleanTitle}`;
  return "untitled";
}

function dedupeDraftList(list) {
  const seenIds = new Set();
  const seenKeys = new Set();
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const key = item.docKey || computeDraftKey({ docId: item.doc_id, title: item.title });
    const id = item.id || (key === "untitled" ? "draft-untitled" : `draft-${out.length + 1}`);
    if (seenIds.has(id) || seenKeys.has(key)) continue;
    seenIds.add(id);
    seenKeys.add(key);
    out.push({ ...item, id, docKey: key });
  }
  return out;
}

function readDrafts() {
  if (!DRAFTS_KEY) return [];
  try {
    const parsed = JSON.parse(localStorage.getItem(DRAFTS_KEY) || "[]");
    if (!Array.isArray(parsed)) return [];
    const deduped = dedupeDraftList(parsed);
    if (deduped.length !== parsed.length) {
      try { localStorage.setItem(DRAFTS_KEY, JSON.stringify(deduped.slice(0, 20))); } catch {}
    }
    return deduped;
  } catch { return []; }
}

function writeDrafts(list) {
  if (!DRAFTS_KEY) return;
  const deduped = dedupeDraftList(list).slice(0, 20);
  try { localStorage.setItem(DRAFTS_KEY, JSON.stringify(deduped)); } catch {}
  syncDraftBadges();
}

function syncDraftBadges() {
  const drafts = readDrafts();
  const sideBadge = document.getElementById("sidebar-draft-count");
  if (sideBadge) {
    sideBadge.textContent = String(drafts.length);
    sideBadge.hidden = drafts.length === 0;
  }
  const tabBadge = document.getElementById("my-docs-tab-count");
  if (tabBadge) tabBadge.textContent = String(drafts.length);
  const kpiDrafts = document.getElementById("my-kpi-drafts");
  if (kpiDrafts) kpiDrafts.textContent = `${drafts.length}건`;
  const kpiTotal = document.getElementById("my-kpi-total");
  if (kpiTotal) kpiTotal.textContent = `${drafts.length}건`;
  renderMyDocsTable(drafts);
}

function renderMyDocsTable(drafts) {
  const tbody = document.getElementById("my-docs-table-body");
  if (!tbody) return;
  if (!drafts.length) {
    tbody.innerHTML = '<tr><td colspan="3" style="text-align:center;padding:28px" class="small">저장된 임시 문서가 없습니다. 상단 \'새 문서 작성\'에서 초안을 작성하고 임시 저장할 수 있습니다.</td></tr>';
    return;
  }
  tbody.innerHTML = drafts.map(d => {
    const metaParts = [
      DOC_TYPE_LABELS[d.doc_type] || "직접 작성",
      d.doc_id ? `ID ${d.doc_id}` : "",
      d.security_level ? `보안 ${d.security_level}` : "",
      d.savedAt ? `마지막 저장 ${d.savedAt}` : "",
    ].filter(Boolean);
    return `
    <tr>
      <td>
        <div class="row" style="gap:7px">
          <span class="tag-pill">임시 초안</span>
          <strong>${escapeMdHtml(d.title || "(제목 없음)")}</strong>
        </div>
        <div class="small">${escapeMdHtml(metaParts.join(" · "))}</div>
      </td>
      <td><span class="status-dot is-muted">임시 저장</span></td>
      <td style="text-align:right">
        <div class="row" style="justify-content:flex-end;gap:6px">
          <button type="button" class="btn btn-sm btn-secondary" data-load-draft="${escapeMdHtml(d.id)}">계속 작성</button>
          <button type="button" class="btn btn-sm btn-danger" data-delete-draft="${escapeMdHtml(d.id)}">삭제</button>
        </div>
      </td>
    </tr>`;
  }).join("");
}

const composeScreen = document.getElementById("screen-compose");
const myDocsScreen = document.getElementById("screen-my-docs");
const draftIdInput = document.getElementById("compose-draft-id");
const autosaveLbl = document.getElementById("compose-autosave-label");
const docIdInput = document.getElementById("doc-id");
const docTypeSelect = document.getElementById("doc-type");
const docEffInput = document.getElementById("doc-eff");
const docReasonInput = document.querySelector('#doc-compose-form input[name="reason"]');
let draftTimer = null;
let isComposeDirty = false;
let isRestoringDraft = false;

function setActiveDraftSession(id) {
  if (!ACTIVE_DRAFT_KEY) return;
  try {
    if (id) sessionStorage.setItem(ACTIVE_DRAFT_KEY, id);
    else sessionStorage.removeItem(ACTIVE_DRAFT_KEY);
  } catch {}
}

function getActiveDraftSession() {
  if (!ACTIVE_DRAFT_KEY) return "";
  try { return sessionStorage.getItem(ACTIVE_DRAFT_KEY) || ""; } catch { return ""; }
}

function switchDocScreen(screen) {
  if (!composeScreen || !myDocsScreen) return;
  const isMy = screen === "my";
  if (isMy && isComposeDirty) {
    saveCurrentDraft({ explicit: false });
  }
  composeScreen.hidden = isMy;
  myDocsScreen.hidden = !isMy;
  document.querySelectorAll(".subtab-btn[data-doc-screen]").forEach(b => {
    b.classList.toggle("is-active", b.dataset.docScreen === (isMy ? "my" : "compose"));
  });
  document.querySelectorAll("#app-sidebar a.nav-item").forEach(a => {
    const href = a.getAttribute("href") || "";
    if (href.endsWith("/ui/documents/new")) a.classList.toggle("is-active", !isMy);
    else if (href.endsWith("/ui/documents/new?tab=my")) a.classList.toggle("is-active", isMy);
  });
  const crumb = document.getElementById("compose-crumb-title");
  if (crumb) crumb.textContent = isMy ? "내 문서 · 등록 현황" : "새 문서 작성";
  if (isMy) syncDraftBadges();
}

document.querySelectorAll("[data-doc-screen]").forEach(btn => {
  btn.addEventListener("click", () => switchDocScreen(btn.dataset.docScreen));
});

function saveCurrentDraft({ explicit = false } = {}) {
  if (!docTitle || !docBodyInput || isRestoringDraft) return;
  clearTimeout(draftTimer);
  const title = docTitle.value.trim();
  const body = docBodyInput.value.trim();
  const docIdVal = (docIdInput?.value || "").trim();
  if (!title && !body && !docIdVal) return;

  const existing = readDrafts();
  const docKey = computeDraftKey({ docId: docIdVal, title });
  const normTitle = title.toLowerCase().replace(/\s+/g, " ");
  const curId = (draftIdInput && draftIdInput.value) || "";

  let matched = existing.find(d =>
    (curId && d.id === curId)
    || d.docKey === docKey
    || (normTitle
        && (!docIdVal || !d.doc_id || String(d.doc_id).trim().toUpperCase() === docIdVal.toUpperCase())
        && String(d.title || "").trim().toLowerCase().replace(/\s+/g, " ") === normTitle)
  );
  if (!matched && !title && !docIdVal) {
    matched = existing.find(d => d.id === "draft-untitled" || d.docKey === "untitled");
  }

  const id = matched
    ? matched.id
    : (curId || (docKey === "untitled" ? "draft-untitled" : `draft-${Date.now()}`));

  if (draftIdInput) draftIdInput.value = id;
  setActiveDraftSession(id);

  const now = new Date().toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit" });
  const record = {
    id,
    docKey,
    title: title || "(제목 없음)",
    body,
    doc_id: docIdVal,
    doc_type: docTypeSelect?.value || "",
    dept_owner: docDeptOwnerSelect?.value || "",
    security_level: docSecSelect?.value || "",
    allowed_depts: docAllowedSelect?.value || "",
    effective_from: docEffInput?.value || "",
    reason: (docReasonInput?.value || "").trim(),
    savedAt: `오늘 ${now}`,
    updatedAt: Date.now(),
  };

  const nextList = existing.filter(d => d.id !== id && d.docKey !== docKey);
  nextList.unshift(record);
  writeDrafts(nextList);
  isComposeDirty = false;
  if (autosaveLbl) autosaveLbl.textContent = explicit ? `임시 저장됨 · ${now}` : `자동 저장됨 · ${now}`;
}

function scheduleDraftAutosave() {
  if (isRestoringDraft) return;
  isComposeDirty = true;
  clearTimeout(draftTimer);
  draftTimer = setTimeout(() => saveCurrentDraft({ explicit: false }), 1200);
}

function loadDraftIntoForm(found, { switchTab = true, labelPrefix = "초안 불러옴" } = {}) {
  if (!found || !docTitle || !docBodyInput) return;
  clearTimeout(draftTimer);
  isRestoringDraft = true;
  docTitle.value = found.title === "(제목 없음)" ? "" : (found.title || "");
  docBodyInput.value = found.body || "";
  if (draftIdInput) draftIdInput.value = found.id;
  if (docIdInput && typeof found.doc_id === "string") docIdInput.value = found.doc_id;
  if (docTypeSelect && found.doc_type && Array.from(docTypeSelect.options).some(o => o.value === found.doc_type)) {
    docTypeSelect.value = found.doc_type;
  }
  if (docDeptOwnerSelect && found.dept_owner && Array.from(docDeptOwnerSelect.options).some(o => o.value === found.dept_owner)) {
    docDeptOwnerSelect.value = found.dept_owner;
  }
  if (docSecSelect && found.security_level && Array.from(docSecSelect.options).some(o => o.value === found.security_level)) {
    docSecSelect.value = found.security_level;
    docSecSelect.dispatchEvent(new Event("change"));
  }
  if (docAllowedSelect && found.allowed_depts && Array.from(docAllowedSelect.options).some(o => o.value === found.allowed_depts && !o.disabled)) {
    docAllowedSelect.value = found.allowed_depts;
  }
  if (docEffInput && found.effective_from) docEffInput.value = found.effective_from;
  if (docReasonInput && typeof found.reason === "string") docReasonInput.value = found.reason;
  composeEditorApi?.reloadFromTextarea();
  setActiveDraftSession(found.id);
  isComposeDirty = false;
  isRestoringDraft = false;
  if (autosaveLbl) autosaveLbl.textContent = `${labelPrefix} · ${found.savedAt || "로컬 저장"}`;
  if (switchTab) switchDocScreen("compose");
}

function resetComposeToBlank() {
  if (!docTitle || !docBodyInput) return;
  clearTimeout(draftTimer);
  isRestoringDraft = true;
  docTitle.value = "";
  docBodyInput.value = "";
  if (draftIdInput) draftIdInput.value = "";
  if (docIdInput) docIdInput.value = "";
  if (docReasonInput) docReasonInput.value = "";
  setActiveDraftSession("");
  composeEditorApi?.reloadFromTextarea();
  isComposeDirty = false;
  isRestoringDraft = false;
  if (autosaveLbl) autosaveLbl.textContent = "새 빈 문서 작성 중";
  switchDocScreen("compose");
  docTitle.focus();
}

document.getElementById("compose-save-draft")?.addEventListener("click", () => saveCurrentDraft({ explicit: true }));

[docTitle, docBodyInput, docIdInput, docReasonInput].filter(Boolean).forEach(el => {
  el.addEventListener("input", scheduleDraftAutosave);
});
[docTypeSelect, docDeptOwnerSelect, docSecSelect, docAllowedSelect, docEffInput].filter(Boolean).forEach(el => {
  el.addEventListener("change", () => {
    if (!isRestoringDraft && ((docTitle?.value || "").trim() || (docBodyInput?.value || "").trim())) {
      scheduleDraftAutosave();
    }
  });
});

/* Flush dirty draft cleanly on page leave WITHOUT spawning duplicate records */
window.addEventListener("pagehide", () => {
  if (isComposeDirty) saveCurrentDraft({ explicit: false });
});

/* Remove local draft once document upload succeeds */
document.addEventListener("htmx:afterSwap", event => {
  if (event.detail.target?.id !== "upload-job-area") return;
  if (event.detail.target.querySelector(".callout.is-danger, .state-note")) return;
  const activeId = (draftIdInput && draftIdInput.value) || getActiveDraftSession();
  if (activeId) {
    writeDrafts(readDrafts().filter(d => d.id !== activeId));
    if (draftIdInput) draftIdInput.value = "";
    setActiveDraftSession("");
    isComposeDirty = false;
  }
});

document.addEventListener("click", event => {
  const newBlankBtn = event.target.closest("[data-new-blank-draft]");
  if (newBlankBtn) {
    resetComposeToBlank();
    return;
  }
  const loadBtn = event.target.closest("[data-load-draft]");
  if (loadBtn) {
    const found = readDrafts().find(d => d.id === loadBtn.dataset.loadDraft);
    if (found) loadDraftIntoForm(found, { switchTab: true, labelPrefix: "임시 초안 이어쓰기" });
    return;
  }
  const delBtn = event.target.closest("[data-delete-draft]");
  if (delBtn) {
    const delId = delBtn.dataset.deleteDraft;
    if (draftIdInput && draftIdInput.value === delId) draftIdInput.value = "";
    if (getActiveDraftSession() === delId) setActiveDraftSession("");
    writeDrafts(readDrafts().filter(d => d.id !== delId));
    return;
  }
  const fmtBtn = event.target.closest("[data-fmt]");
  if (fmtBtn && docBodyInput) {
    if (composeEditorApi) {
      composeEditorApi.applyToolbarFormat(fmtBtn.dataset.fmt);
    }
  }
});

/* Resume active draft cleanly when returning to /ui/documents/new (same document = same draft!) */
if (composeScreen && docTitle && docBodyInput) {
  const params = new URLSearchParams(location.search);
  const targetDocParam = (params.get("doc_id") || docIdInput?.value || "").trim();
  const drafts = readDrafts();
  let autoResume = null;
  if (targetDocParam) {
    autoResume = drafts.find(d => d.docKey === computeDraftKey({ docId: targetDocParam }));
  } else if (params.get("tab") !== "my") {
    const activeSessionId = getActiveDraftSession();
    if (activeSessionId) {
      autoResume = drafts.find(d => d.id === activeSessionId) || null;
    }
  }
  if (autoResume) {
    loadDraftIntoForm(autoResume, { switchTab: false, labelPrefix: "이전 초안 이어쓰기" });
  }
}
syncDraftBadges();

/* Manager Docs Client-Side Filters (Screen 15) */
const mgrTable = document.getElementById("mgr-docs-table");
if (mgrTable) {
  let activeType = "all";
  const scopeSel = document.getElementById("mgr-scope-filter");
  const applyMgrFilter = () => {
    const scopeVal = scopeSel?.value || "";
    mgrTable.querySelectorAll("tbody tr").forEach(tr => {
      const dt = tr.dataset.docType || "";
      const sc = tr.dataset.docScope || "";
      const typeOk = activeType === "all"
        || (activeType === "official_policy" && dt === "official_policy")
        || (activeType === "guide" && dt !== "official_policy");
      const scopeOk = !scopeVal || sc.split(",").includes(scopeVal);
      tr.hidden = !(typeOk && scopeOk);
    });
  };
  document.querySelectorAll("[data-mgr-type]").forEach(btn => {
    btn.addEventListener("click", () => {
      activeType = btn.dataset.mgrType;
      document.querySelectorAll("[data-mgr-type]").forEach(b => {
        b.classList.toggle("is-accent", b === btn);
        b.classList.toggle("is-white", b !== btn);
      });
      applyMgrFilter();
    });
  });
  scopeSel?.addEventListener("change", applyMgrFilter);
}

/* Admin Feedback Master-Detail & Search (Screen 18) */
const fbList = document.getElementById("fb-master-list");
if (fbList) {
  fbList.addEventListener("click", event => {
    const row = event.target.closest("[data-fb-row]");
    if (!row) return;
    fbList.querySelectorAll("[data-fb-row]").forEach(r => r.classList.toggle("is-highlight", r === row));
    const setText = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    setText("fb-det-type", row.dataset.fbType || "");
    setText("fb-det-status", row.dataset.fbStatus || "");
    setText("fb-det-meta", `신고자: ${row.dataset.fbReporter || "-"} · 접수 ${row.dataset.fbCreated || "-"}`);
    setText("fb-det-question", row.dataset.fbQuestion || "");
    setText("fb-det-comment", row.dataset.fbComment || "");
    setText("fb-det-answer", row.dataset.fbAnswer || "");
  });
  document.getElementById("fb-search-input")?.addEventListener("input", event => {
    const q = event.target.value.trim().toLowerCase();
    fbList.querySelectorAll("[data-fb-row]").forEach(row => {
      row.hidden = Boolean(q && !row.textContent.toLowerCase().includes(q));
    });
  });
}

/* Unified Admin OJT Clickable KPI + Category Master-Detail (Design System v10.1) + Manager OJT Slots */
(() => {
  const mgrForm = document.getElementById("manager-ojt-form");
  if (mgrForm) {
    const mgrHidden = document.getElementById("manager-ojt-combined");
    const mgrSlots = Array.from(mgrForm.querySelectorAll("[data-mgr-ojt-slot]"));
    const syncMgr = () => {
      if (mgrHidden) {
        mgrHidden.value = mgrSlots.map(i => i.value.trim()).filter(Boolean).join("\n");
      }
    };
    mgrSlots.forEach(i => i.addEventListener("input", syncMgr));
    mgrForm.addEventListener("submit", syncMgr);
  }

  const workspace = document.getElementById("ojt-unified-workspace");
  const form = document.getElementById("admin-ojt-unified-form");
  if (!workspace || !form) return;

  const OJT_CACHE_KEY = "upmutok.ojt.saved.v1";
  const defaultScope = workspace.dataset.defaultScope || "COMMON";
  const scopeInput = document.getElementById("ojt-target-scope");
  const scopeHint = document.getElementById("ojt-scope-hint");
  const editorTitle = document.getElementById("ojt-editor-title");
  const editorGroupTag = document.getElementById("ojt-editor-group-tag");
  const slotCountEl = document.getElementById("ojt-slot-count");
  const combinedTa = document.getElementById("ojt-combined-questions");
  const slots = Array.from(form.querySelectorAll("[data-ojt-slot]"));
  const tbody = document.getElementById("ojt-items-tbody");
  const totalBadge = document.getElementById("ojt-total-badge");
  const allPill = document.getElementById("ojt-cat-all-pill");
  const kpiTotalEl = document.getElementById("ojt-kpi-total");
  const kpiCommonEl = document.getElementById("ojt-kpi-common");
  const kpiDeptEl = document.getElementById("ojt-kpi-dept");
  const viewAll = document.getElementById("ojt-view-all");
  const viewCat = document.getElementById("ojt-view-category");
  const viewPending = document.getElementById("ojt-view-pending");

  const catMeta = {};
  document.querySelectorAll("#ojt-category-list [data-ojt-cat]").forEach(btn => {
    const code = btn.dataset.ojtCat;
    if (code && code !== "__ALL__") {
      catMeta[code] = {
        label: btn.dataset.catLabel || code,
        group: btn.dataset.catGroup || "카테고리",
      };
    }
  });

  function loadKnownMap() {
    let map = {};
    try {
      const saved = JSON.parse(localStorage.getItem(OJT_CACHE_KEY) || "{}");
      if (saved && typeof saved === "object") map = saved;
    } catch {}
    try {
      const serverQuestions = JSON.parse(workspace.dataset.initialQuestions || "[]");
      if (Array.isArray(serverQuestions)) {
        map[defaultScope] = serverQuestions.map(q => String(q || "").trim()).filter(Boolean).slice(0, 3);
      }
    } catch {}
    return map;
  }

  const knownMap = loadKnownMap();
  let currentView = "__ALL__";

  function syncSlotsToHidden() {
    const vals = [];
    slots.forEach((inp, idx) => {
      const v = inp.value.trim();
      if (v) vals.push(v);
      const st = form.querySelector(`[data-ojt-slot-status="${idx + 1}"]`);
      if (st) {
        st.textContent = v ? "노출 중" : "비어 있음";
        st.className = v ? "status-dot is-success" : "status-dot is-muted";
      }
    });
    if (combinedTa) combinedTa.value = vals.slice(0, 3).join("\n");
    if (slotCountEl) slotCountEl.textContent = `등록됨 ${Math.min(3, vals.length)} / 3건`;
    return vals.slice(0, 3);
  }

  function renderSummaryAndTable() {
    const entries = [];
    let commonCount = 0;
    let deptCount = 0;
    const scopeOrder = Object.keys(knownMap).sort((a, b) => (a === defaultScope ? -1 : b === defaultScope ? 1 : a.localeCompare(b)));
    scopeOrder.forEach(scope => {
      const list = Array.isArray(knownMap[scope]) ? knownMap[scope].filter(Boolean) : [];
      if (scope === defaultScope || scope === "__PUBLIC__") commonCount += list.length;
      else deptCount += list.length;
      list.forEach((q, idx) => {
        entries.push({
          scope,
          label: catMeta[scope]?.label || scope,
          seq: idx + 1,
          question: q,
        });
      });
    });

    if (totalBadge) totalBadge.textContent = `확인됨 ${entries.length}건`;
    if (allPill) allPill.textContent = `${entries.length}건`;
    if (kpiTotalEl) kpiTotalEl.textContent = `${entries.length}건`;
    if (kpiCommonEl) kpiCommonEl.textContent = `${(knownMap[defaultScope] || []).filter(Boolean).length} / 3건`;
    if (kpiDeptEl) kpiDeptEl.textContent = `${deptCount}건`;

    document.querySelectorAll("#ojt-category-list [data-ojt-cat]").forEach(btn => {
      const code = btn.dataset.ojtCat;
      if (code === "__ALL__") return;
      const pill = btn.querySelector("[data-ojt-count-pill]");
      if (!pill) return;
      if (Object.prototype.hasOwnProperty.call(knownMap, code)) {
        const cnt = (knownMap[code] || []).filter(Boolean).length;
        pill.className = cnt > 0 ? "status-dot is-success" : "status-dot is-muted";
        pill.textContent = `${cnt} / 3건`;
      } else {
        pill.className = "badge-soon";
        pill.textContent = "미조회";
      }
    });

    if (tbody) {
      if (!entries.length) {
        tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:28px" class="small">현재 조회된 추천 질문이 없습니다. 좌측 카테고리를 선택해 등록해 주세요.</td></tr>';
      } else {
        tbody.innerHTML = entries.map(item => `
          <tr data-ojt-item-scope="${escapeMdHtml(item.scope)}">
            <td><span class="ojt-slot-num">${item.seq}</span></td>
            <td><span class="tag-pill">${escapeMdHtml(item.label.replace(/\s*\([^)]+\)$/, ""))}</span></td>
            <td><strong style="font-size:13px;font-weight:600;color:var(--text-primary)">${escapeMdHtml(item.question)}</strong></td>
            <td><span class="status-dot is-success">노출 중</span></td>
            <td style="text-align:right">
              <button type="button" class="btn btn-sm btn-secondary" data-pick-ojt-dept="${escapeMdHtml(item.scope)}" data-pick-ojt-slot="${item.seq}">편집</button>
            </td>
          </tr>`).join("");
      }
    }
  }

  function selectOjtView(code, { focusSlot = 0, kpiKey = null } = {}) {
    currentView = code;
    const isAll = code === "__ALL__";
    const isPending = code === "__PENDING__";

    if (viewAll) viewAll.hidden = !isAll;
    if (viewPending) viewPending.hidden = !isPending;
    if (viewCat) viewCat.hidden = isAll || isPending;

    document.querySelectorAll("#ojt-category-list [data-ojt-cat]").forEach(btn => {
      btn.classList.toggle("is-active", btn.dataset.ojtCat === code);
    });

    const activeKpi = kpiKey || (isAll ? "all" : isPending ? "pending" : (code === defaultScope || code === "__PUBLIC__" ? "common" : "dept"));
    document.querySelectorAll("[data-ojt-kpi]").forEach(btn => {
      const sel = btn.dataset.ojtKpi === activeKpi;
      btn.classList.toggle("is-selected", sel);
      btn.setAttribute("aria-selected", String(sel));
    });

    if (!isAll && !isPending) {
      const isPublic = code === "__PUBLIC__";
      if (scopeInput) scopeInput.value = code;
      form.action = isPublic
        ? (form.dataset.publicAction || "/ui/admin/ojt/public")
        : (form.dataset.deptAction || "/ui/admin/ojt/department");
      if (editorTitle) editorTitle.textContent = catMeta[code]?.label || code;
      if (editorGroupTag) editorGroupTag.textContent = catMeta[code]?.group || "카테고리";
      if (scopeHint) {
        scopeHint.textContent = isPublic
          ? "비회원 공개 포털 검색 초기 화면에 아래 항목이 최대 3건 노출됩니다."
          : "선택한 카테고리 소속 임직원의 검색 초기 화면에 아래 항목이 최대 3건 노출됩니다. 항목을 바로 수정한 뒤 저장하세요.";
      }
      const items = Array.isArray(knownMap[code]) ? knownMap[code] : [];
      slots.forEach((inp, i) => { inp.value = items[i] || ""; });
      syncSlotsToHidden();
      if (focusSlot > 0) {
        slots[Math.max(0, Math.min(slots.length - 1, focusSlot - 1))]?.focus();
      }
    }
  }

  slots.forEach(inp => inp.addEventListener("input", syncSlotsToHidden));
  form.addEventListener("click", event => {
    const clearBtn = event.target.closest("[data-ojt-clear-slot]");
    if (!clearBtn) return;
    const idx = Number(clearBtn.dataset.ojtClearSlot) - 1;
    if (slots[idx]) {
      slots[idx].value = "";
      slots[idx].focus();
      syncSlotsToHidden();
    }
  });

  form.addEventListener("submit", () => {
    const vals = syncSlotsToHidden();
    const curScope = scopeInput?.value || defaultScope;
    knownMap[curScope] = vals;
    try { localStorage.setItem(OJT_CACHE_KEY, JSON.stringify(knownMap)); } catch {}
  });

  document.addEventListener("click", event => {
    const kpiBtn = event.target.closest("[data-ojt-kpi]");
    if (kpiBtn) {
      const k = kpiBtn.dataset.ojtKpi;
      if (k === "all") selectOjtView("__ALL__", { kpiKey: "all" });
      else if (k === "common") selectOjtView(defaultScope, { kpiKey: "common" });
      else if (k === "pending") selectOjtView("__PENDING__", { kpiKey: "pending" });
      else if (k === "dept") {
        const firstDept = Object.keys(catMeta).find(c => c !== defaultScope && c !== "__PUBLIC__") || defaultScope;
        selectOjtView(firstDept, { kpiKey: "dept" });
      }
      return;
    }
    const catBtn = event.target.closest("[data-ojt-cat]");
    if (catBtn) {
      selectOjtView(catBtn.dataset.ojtCat || "__ALL__");
      return;
    }
    const pickBtn = event.target.closest("[data-pick-ojt-dept]");
    if (pickBtn) {
      selectOjtView(pickBtn.dataset.pickOjtDept || defaultScope, {
        focusSlot: Number(pickBtn.dataset.pickOjtSlot || 1),
      });
    }
  });

  renderSummaryAndTable();
  selectOjtView("__ALL__", { kpiKey: "all" });
})();

/* System Settings Danger Zone 3-Step Unlock Gate + Modal 05 */
const packForm = document.getElementById("pack-switch-form");
const sysChk = document.getElementById("sys-confirm-1");
const sysInp = document.getElementById("sys-confirm-2");
const sysBtn = document.getElementById("sys-unlock-submit");
if (packForm && sysChk && sysInp && sysBtn) {
  const expectedPack = packForm.dataset.currentPack || "it_service";
  const gate3 = document.getElementById("sys-gate3-status");
  const syncGate = () => {
    const unlocked = sysChk.checked && sysInp.value.trim() === expectedPack;
    sysBtn.disabled = !unlocked;
    if (gate3) {
      gate3.textContent = unlocked ? "준비 완료" : "미완료";
      gate3.classList.toggle("is-success", unlocked);
      gate3.classList.toggle("is-warning", !unlocked);
    }
  };
  sysChk.addEventListener("change", syncGate);
  sysInp.addEventListener("input", syncGate);

  sysBtn.addEventListener("click", () => {
    const modal = document.getElementById("pack-confirm-modal");
    const target = document.getElementById("target-pack")?.value || expectedPack;
    const summary = document.getElementById("pack-modal-summary");
    if (summary) summary.textContent = `${expectedPack} → ${target} 전환 시 모든 임직원의 검색 대상과 AI 답변 근거 기준이 즉시 변경됩니다.`;
    if (modal) modal.hidden = false;
  });
  document.getElementById("pack-modal-exec")?.addEventListener("click", () => {
    packForm.submit();
  });
}

/* System Settings Entry Password Re-Verification Gate (Sidebar Modal + Direct-URL Page Gate) */
(() => {
  const REAUTH_KEY = "upmutok.settings.reauth";
  const LOGIN_ID_KEY = "upmutok.login_id";
  const REAUTH_TTL_MS = 10 * 60 * 1000;
  const isSettingsPage = location.pathname.replace(/\/+$/, "") === "/ui/admin/settings";

  function readReauthTicket() {
    try {
      const parsed = JSON.parse(sessionStorage.getItem(REAUTH_KEY) || "null");
      if (!parsed || typeof parsed.ts !== "number") return null;
      if (Date.now() - parsed.ts > REAUTH_TTL_MS) {
        sessionStorage.removeItem(REAUTH_KEY);
        return null;
      }
      return parsed;
    } catch { return null; }
  }

  function clearReauthTicket() {
    try { sessionStorage.removeItem(REAUTH_KEY); } catch {}
  }

  function storeReauthTicket(userId, loginId) {
    try {
      if (loginId) sessionStorage.setItem(LOGIN_ID_KEY, loginId);
      sessionStorage.setItem(REAUTH_KEY, JSON.stringify({ userId: userId || "", ts: Date.now() }));
    } catch {}
  }

  function readSavedLoginId() {
    try { return sessionStorage.getItem(LOGIN_ID_KEY) || ""; } catch { return ""; }
  }

  /* Leaving System Settings always re-locks it so the next entry requires password confirmation again */
  if (!isSettingsPage) {
    clearReauthTicket();
  }

  async function verifyAdminPassword({ identifier, password, expectedUserId }) {
    const id = String(identifier || "").trim();
    const pw = String(password || "");
    if (!id || !pw) {
      return { ok: false, message: "관리자 아이디와 비밀번호를 모두 입력해 주세요." };
    }
    try {
      const res = await fetch("/api/v1/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identifier: id, password: pw }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const retry = res.headers.get("Retry-After") ?? data.error?.retry_after;
        return {
          ok: false,
          message: retry
            ? `${retry}초 후에 다시 시도해 주세요.`
            : (data.error?.message || "아이디 또는 비밀번호를 확인해 주세요."),
        };
      }
      const meRes = await fetch("/api/v1/auth/me", { cache: "no-store" });
      if (!meRes.ok) {
        return { ok: false, message: "관리자 권한을 확인할 수 없습니다. 다시 로그인해 주세요." };
      }
      const me = await meRes.json().catch(() => ({}));
      if (String(me.role || "").toLowerCase() !== "admin") {
        return { ok: false, message: "전사 관리자 계정의 비밀번호로만 시스템 설정에 진입할 수 있습니다.", nonAdmin: true };
      }
      if (expectedUserId && me.user_id && String(me.user_id) !== String(expectedUserId)) {
        storeReauthTicket(me.user_id, id);
      } else {
        storeReauthTicket(me.user_id || expectedUserId, id);
      }
      return { ok: true, userId: me.user_id || expectedUserId };
    } catch {
      return { ok: false, message: "연결 상태를 확인하고 다시 시도해 주세요." };
    }
  }

  /* 1. Sidebar '시스템 설정' click -> prompt password confirmation modal before entering */
  const reauthModal = document.getElementById("settings-reauth-modal");
  const reauthModalForm = document.getElementById("settings-reauth-modal-form");
  const reauthModalId = document.getElementById("reauth-modal-id");
  const reauthModalPw = document.getElementById("reauth-modal-pw");
  const reauthModalErr = document.getElementById("reauth-modal-error");
  const reauthModalBtn = document.getElementById("reauth-modal-submit");

  document.querySelectorAll("[data-settings-reauth-link]").forEach(link => {
    link.addEventListener("click", event => {
      if (isSettingsPage || !reauthModal || !reauthModalForm) return;
      event.preventDefault();
      const targetHref = link.getAttribute("href") || reauthModalForm.dataset.reauthTarget || "/ui/admin/settings";
      reauthModalForm.dataset.reauthTarget = targetHref;
      const savedId = readSavedLoginId();
      if (reauthModalId) reauthModalId.value = savedId;
      if (reauthModalPw) reauthModalPw.value = "";
      if (reauthModalErr) reauthModalErr.textContent = "";
      reauthModal.hidden = false;
      setTimeout(() => {
        (savedId ? reauthModalPw : reauthModalId)?.focus();
      }, 20);
    });
  });

  reauthModalForm?.addEventListener("submit", async event => {
    event.preventDefault();
    if (!reauthModalBtn || reauthModalBtn.disabled) return;
    reauthModalBtn.disabled = true;
    const origText = reauthModalBtn.textContent;
    reauthModalBtn.textContent = "확인 중...";
    if (reauthModalErr) reauthModalErr.textContent = "";
    const result = await verifyAdminPassword({
      identifier: reauthModalId?.value,
      password: reauthModalPw?.value,
      expectedUserId: reauthModalForm.dataset.reauthUserId || "",
    });
    if (result.ok) {
      location.assign(reauthModalForm.dataset.reauthTarget || "/ui/admin/settings");
      return;
    }
    if (reauthModalErr) reauthModalErr.textContent = result.message;
    if (result.nonAdmin) {
      setTimeout(() => location.assign("/ui"), 1200);
    } else if (reauthModalPw) {
      reauthModalPw.value = "";
      reauthModalPw.focus();
    }
    reauthModalBtn.disabled = false;
    reauthModalBtn.textContent = origText;
  });

  /* 2. Direct /ui/admin/settings page gate + bfcache/relock enforcement */
  const pageGate = document.getElementById("settings-reauth-gate");
  const protectedWrap = document.getElementById("settings-protected-content");
  const gateForm = document.getElementById("settings-gate-form");
  const gateId = document.getElementById("reauth-gate-id");
  const gatePw = document.getElementById("reauth-gate-pw");
  const gateErr = document.getElementById("reauth-gate-error");
  const gateBtn = document.getElementById("reauth-gate-submit");
  const relockBtn = document.getElementById("settings-relock-btn");
  const verifiedBadge = document.getElementById("settings-verified-badge");

  function syncSettingsLockState() {
    if (!pageGate || !protectedWrap) return;
    const expectedUid = pageGate.dataset.reauthUserId || "";
    const ticket = readReauthTicket();
    const unlocked = Boolean(ticket && (!expectedUid || !ticket.userId || String(ticket.userId) === String(expectedUid)));
    pageGate.hidden = unlocked;
    protectedWrap.hidden = !unlocked;
    if (relockBtn) relockBtn.hidden = !unlocked;
    if (verifiedBadge) verifiedBadge.hidden = !unlocked;
    const fabWrap = document.getElementById("gw-fab-wrap");
    const fabWidget = document.getElementById("gw-widget");
    if (!unlocked) {
      if (fabWrap) fabWrap.hidden = true;
      if (fabWidget) fabWidget.hidden = true;
    } else if (fabWrap && (!fabWidget || fabWidget.hidden)) {
      fabWrap.hidden = false;
    }
    if (!unlocked) {
      const savedId = readSavedLoginId();
      if (gateId && !gateId.value && savedId) gateId.value = savedId;
      if (gatePw) gatePw.value = "";
      setTimeout(() => {
        (gateId?.value ? gatePw : gateId)?.focus();
      }, 20);
    }
  }

  if (pageGate && protectedWrap) {
    syncSettingsLockState();
    window.addEventListener("pageshow", syncSettingsLockState);
    relockBtn?.addEventListener("click", () => {
      clearReauthTicket();
      if (gateErr) gateErr.textContent = "";
      syncSettingsLockState();
    });
    gateForm?.addEventListener("submit", async event => {
      event.preventDefault();
      if (!gateBtn || gateBtn.disabled) return;
      gateBtn.disabled = true;
      const origText = gateBtn.textContent;
      gateBtn.textContent = "확인 중...";
      if (gateErr) gateErr.textContent = "";
      const result = await verifyAdminPassword({
        identifier: gateId?.value,
        password: gatePw?.value,
        expectedUserId: pageGate.dataset.reauthUserId || "",
      });
      if (result.ok) {
        if (gatePw) gatePw.value = "";
        syncSettingsLockState();
      } else {
        if (gateErr) gateErr.textContent = result.message;
        if (result.nonAdmin) {
          setTimeout(() => location.assign("/ui"), 1200);
        } else if (gatePw) {
          gatePw.value = "";
          gatePw.focus();
        }
      }
      gateBtn.disabled = false;
      gateBtn.textContent = origText;
    });
  }
})();

/* Groupware Floating Widget Toggle + Top Portal Search + Multi-Turn Accumulation */
const gwFabWrap = document.querySelector("#gw-fab-wrap");
const gwFabBtn = document.querySelector("#gw-fab-btn");
const gwWidget = document.querySelector("#gw-widget");
const gwClose = document.querySelector("#gw-widget-close");
const gwSearchForm = document.getElementById("gw-search-form");
const gwAskForm = document.getElementById("gw-ask-form");
const gwSearchInput = document.getElementById("gw-search-input");
const gwAskInput = document.getElementById("gw-ask-input");
const gwModeHint = document.getElementById("gw-mode-hint");
const gwScroll = document.getElementById("gw-widget-scroll");
const gwHistory = document.getElementById("gw-widget-history");
const gwResult = document.getElementById("gw-widget-result");
let gwLastPrompt = null;

function openGwWidget(mode = "search") {
  if (!gwWidget) return;
  gwWidget.hidden = false;
  if (gwFabWrap) gwFabWrap.hidden = true;
  setGwMode(mode);
}

document.getElementById("gw-portal-search-form")?.addEventListener("submit", event => {
  event.preventDefault();
  const q = document.getElementById("gw-portal-search-input")?.value.trim();
  if (!q) return;
  openGwWidget("search");
  if (gwSearchInput && gwSearchForm) {
    gwSearchInput.value = q;
    if (window.htmx) window.htmx.trigger(gwSearchForm, "submit");
    else gwSearchForm.requestSubmit();
  }
});

const initialGwWelcomeHtml = gwResult?.innerHTML || '<div class="callout" data-gw-welcome>현재 화면을 벗어나지 않고 사내 규정을 바로 질문하거나 검색해 보세요.</div>';

document.getElementById("gw-widget-clear")?.addEventListener("click", () => {
  if (gwHistory) gwHistory.innerHTML = "";
  if (gwResult) gwResult.innerHTML = initialGwWelcomeHtml;
  const docIds = document.getElementById("gw-ask-doc-ids");
  if (docIds) docIds.value = "";
  const scopeBar = document.getElementById("gw-qa-scope");
  if (scopeBar) scopeBar.hidden = true;
});

function archivePreviousGwTurn() {
  if (!gwHistory || !gwResult) return;
  if (gwResult.querySelector("[data-gw-welcome]") || !gwResult.querySelector(".result-section")) return;
  const archived = document.createElement("div");
  archived.className = "gw-turn-archived";
  while (gwResult.firstChild) {
    const node = gwResult.firstChild;
    if (node.id === "ui-citation") node.removeAttribute("id");
    archived.appendChild(node);
  }
  gwHistory.appendChild(archived);
}

function buildGwUserBubble(promptObj) {
  const wrap = document.createElement("div");
  wrap.className = "gw-msg-user-row";
  const badge = promptObj.mode === "ask" ? "AI 질문 · 전송됨" : "문서 검색 · 전송됨";
  wrap.innerHTML = `<div class="gw-msg-user"><div class="gw-msg-meta">${escapeMdHtml(badge)}</div><div>${escapeMdHtml(promptObj.text)}</div></div>`;
  return wrap;
}

function showGwPendingState(promptObj) {
  if (!gwResult) return;
  gwResult.replaceChildren();
  if (promptObj && promptObj.text) {
    gwResult.appendChild(buildGwUserBubble(promptObj));
  }
  const loader = document.createElement("div");
  loader.className = "gw-msg-loading";
  loader.setAttribute("role", "status");
  const statusText = promptObj?.mode === "ask"
    ? "사내 공식 규정 근거를 확인하고 답변을 생성하고 있습니다..."
    : (promptObj?.mode === "doc"
      ? "문서 원문을 불러오고 있습니다..."
      : "사내 규정과 용어를 검색하고 있습니다...");
  loader.innerHTML = `
    <div class="gw-loading-head">
      <span class="gw-dots" aria-hidden="true"><span></span><span></span><span></span></span>
      <span>${escapeMdHtml(statusText)}</span>
    </div>
    <div class="gw-skeleton-line" style="width:92%"></div>
    <div class="gw-skeleton-line" style="width:74%"></div>`;
  gwResult.appendChild(loader);
  if (gwScroll) gwScroll.scrollTop = gwScroll.scrollHeight;
}

function setGwMode(mode) {
  if (!gwSearchForm || !gwAskForm) return;
  const isAsk = mode === "ask";
  gwSearchForm.hidden = isAsk;
  gwAskForm.hidden = !isAsk;
  if (gwModeHint) {
    gwModeHint.textContent = isAsk ? "AI 근거 답변 모드" : "기본: 빠른 문서 검색";
  }
  document.querySelectorAll("[data-gw-mode]").forEach(btn => {
    btn.classList.remove("is-active-search", "is-active-ask");
    if (btn.dataset.gwMode === mode) {
      btn.classList.add(isAsk ? "is-active-ask" : "is-active-search");
    }
  });
  (isAsk ? gwAskInput : gwSearchInput)?.focus();
}

document.querySelectorAll("[data-gw-mode]").forEach(btn => {
  btn.addEventListener("click", () => setGwMode(btn.dataset.gwMode));
});

[gwSearchInput, gwAskInput].filter(Boolean).forEach(inp => {
  inp.addEventListener("keydown", event => {
    if (event.key === "Enter" && (event.isComposing || event.keyCode === 229)) {
      event.preventDefault();
      return;
    }
    if (event.key === "Tab" && !event.shiftKey) {
      event.preventDefault();
      setGwMode(inp === gwSearchInput ? "ask" : "search");
    }
  });
});

if (gwResult) {
  let gwInFlight = false;

  document.addEventListener("htmx:beforeRequest", event => {
    const elt = event.detail.elt;
    if (!elt) return;
    if (elt === gwSearchForm || elt === gwAskForm) {
      if (gwInFlight) {
        event.preventDefault();
        return;
      }
      gwInFlight = true;
      archivePreviousGwTurn();
      const isAsk = elt === gwAskForm;
      const input = isAsk ? gwAskInput : gwSearchInput;
      const text = (input?.value || "").trim();
      gwLastPrompt = { mode: isAsk ? "ask" : "search", text };
      const btn = elt.querySelector('button[type="submit"]');
      if (btn) {
        btn.classList.add("is-loading");
        if (btn.dataset.loadingLabel) btn.textContent = btn.dataset.loadingLabel;
      }
      showGwPendingState(gwLastPrompt);
    } else if (gwScroll?.contains(elt) && event.detail.target === gwResult) {
      archivePreviousGwTurn();
      gwLastPrompt = null;
      showGwPendingState({ mode: "doc", text: "" });
    }
  });

  document.addEventListener("htmx:afterRequest", event => {
    const elt = event.detail.elt;
    if (elt === gwSearchForm || elt === gwAskForm) {
      gwInFlight = false;
      const btn = elt.querySelector('button[type="submit"]');
      if (btn) {
        btn.classList.remove("is-loading");
        if (btn.dataset.idleLabel) btn.textContent = btn.dataset.idleLabel;
      }
      if (elt === gwAskForm && event.detail.successful && gwAskInput) {
        gwAskInput.value = "";
      }
    }
  });

  document.addEventListener("htmx:sendAbort", () => {
    gwInFlight = false;
  });

  document.addEventListener("htmx:afterSwap", event => {
    if (event.detail.target !== gwResult) return;
    if (gwLastPrompt && gwLastPrompt.text) {
      gwResult.prepend(buildGwUserBubble(gwLastPrompt));
      gwLastPrompt = null;
    }
    gwResult.querySelectorAll("[data-qa-suggestion], [data-ask-doc]").forEach(btn => {
      btn.hidden = false;
    });
    gwResult.querySelectorAll('[hx-target="#ui-result"]').forEach(node => {
      node.setAttribute("hx-target", "#gw-widget-result");
      node.setAttribute("hx-sync", "#gw-widget-result:drop");
      window.htmx?.process?.(node);
    });
    if (gwScroll) gwScroll.scrollTop = gwScroll.scrollHeight;
  });

  const gwScopeBar = document.getElementById("gw-qa-scope");
  const gwScopeTitle = document.getElementById("gw-qa-scope-title");
  const gwDocIdsInput = document.getElementById("gw-ask-doc-ids");
  document.getElementById("gw-qa-scope-clear")?.addEventListener("click", () => {
    if (gwDocIdsInput) gwDocIdsInput.value = "";
    if (gwScopeBar) gwScopeBar.hidden = true;
    gwAskInput?.focus();
  });

  gwScroll?.addEventListener("click", event => {
    const quickAsk = event.target.closest("[data-gw-quick-ask]");
    if (quickAsk && gwAskInput && gwAskForm) {
      setGwMode("ask");
      gwAskInput.value = quickAsk.dataset.gwQuickAsk || "";
      if (window.htmx) window.htmx.trigger(gwAskForm, "submit");
      else gwAskForm.requestSubmit();
      return;
    }
    const quick = event.target.closest("[data-gw-quick]");
    if (quick && gwSearchInput && gwSearchForm) {
      setGwMode("search");
      gwSearchInput.value = quick.dataset.gwQuick || "";
      if (window.htmx) window.htmx.trigger(gwSearchForm, "submit");
      else gwSearchForm.requestSubmit();
      return;
    }
    const askDoc = event.target.closest("[data-ask-doc]");
    if (askDoc && gwAskInput) {
      if (gwDocIdsInput) gwDocIdsInput.value = askDoc.dataset.askDoc || "";
      if (gwScopeTitle) gwScopeTitle.textContent = `선택 문서 · ${askDoc.dataset.docTitle || askDoc.dataset.askDoc}`;
      if (gwScopeBar) gwScopeBar.hidden = false;
      setGwMode("ask");
      return;
    }
    const sug = event.target.closest("[data-qa-suggestion]");
    if (sug && gwAskInput && gwAskForm) {
      setGwMode("ask");
      gwAskInput.value = sug.dataset.qaSuggestion || "";
      if (window.htmx) window.htmx.trigger(gwAskForm, "submit");
      else gwAskForm.requestSubmit();
    }
  });
}

if (gwFabBtn && gwWidget) {
  const defaultGwMode = gwWidget.dataset.defaultMode === "ask" ? "ask" : "search";
  const currentGwMode = () => (gwAskForm && !gwAskForm.hidden ? "ask" : (gwSearchForm && !gwSearchForm.hidden ? "search" : defaultGwMode));
  gwFabBtn.addEventListener("click", () => {
    openGwWidget(currentGwMode());
  });
  gwClose?.addEventListener("click", () => {
    gwWidget.hidden = true;
    if (gwFabWrap) gwFabWrap.hidden = false;
  });
  document.addEventListener("keydown", event => {
    const settingsLocked = Boolean(document.getElementById("settings-reauth-gate") && !document.getElementById("settings-reauth-gate").hidden);
    if (settingsLocked) return;
    if ((event.metaKey || event.ctrlKey) && event.key === ".") {
      event.preventDefault();
      if (gwWidget.hidden) {
        openGwWidget(currentGwMode());
      } else {
        gwWidget.hidden = true;
        if (gwFabWrap) gwFabWrap.hidden = false;
      }
    } else if (event.key === "Escape" && !gwWidget.hidden && !document.querySelector(".modal-backdrop:not([hidden])")) {
      gwWidget.hidden = true;
      if (gwFabWrap) gwFabWrap.hidden = false;
    }
  });
}

/* Groupware Widget -> Main Workspace Conversation Handoff & Multi-Turn Continuation */
const GW_HANDOFF_KEY = "upmutok.gw.handoff.v1";

function serializeGwTurnNode(node) {
  const clone = node.cloneNode(true);
  clone.querySelectorAll('[hx-target="#gw-widget-result"]').forEach(el => {
    el.setAttribute("hx-target", "#ui-result");
    el.setAttribute("hx-sync", "#ui-result:replace");
  });
  clone.querySelectorAll("#ui-citation").forEach(el => el.removeAttribute("id"));
  return clone.innerHTML;
}

document.getElementById("gw-expand-workspace")?.addEventListener("click", () => {
  const turns = [];
  if (gwHistory) {
    gwHistory.querySelectorAll(":scope > .gw-turn-archived").forEach(turnEl => {
      const html = serializeGwTurnNode(turnEl).trim();
      if (html) turns.push(html);
    });
  }
  if (gwResult && !gwResult.querySelector("[data-gw-welcome]") && !gwResult.querySelector(".gw-msg-loading")) {
    const hasContent = gwResult.querySelector(".result-section, .gw-msg-user-row, .state-note");
    if (hasContent) {
      const html = serializeGwTurnNode(gwResult).trim();
      if (html) turns.push(html);
    }
  }
  const mode = gwAskForm && !gwAskForm.hidden ? "ask" : "search";
  const draft = (mode === "ask" ? gwAskInput?.value : gwSearchInput?.value) || "";
  if (turns.length || draft.trim()) {
    try {
      sessionStorage.setItem(GW_HANDOFF_KEY, JSON.stringify({
        turns,
        mode,
        draft: draft.trim(),
        ts: Date.now(),
      }));
    } catch {}
  } else {
    try { sessionStorage.removeItem(GW_HANDOFF_KEY); } catch {}
  }
});

/* Thread-Style Multi-Turn Workspace Chat Controller + Groupware Handoff Restoration */
(() => {
  const deskStage = document.getElementById("content");
  const deskChatScroll = document.getElementById("desk-chat-scroll");
  const deskResult = document.getElementById("ui-result");
  const threadHist = document.getElementById("desk-thread-history");
  const threadBanner = document.getElementById("desk-thread-banner");
  const threadBannerText = document.getElementById("desk-thread-banner-text");
  const newChatBtn = document.getElementById("desk-new-chat-btn");
  const threadTitleEl = document.getElementById("desk-thread-title");
  const deskSearchForm = document.getElementById("desk-search-form");
  const deskQaForm = document.getElementById("desk-qa-form");
  if (!deskStage?.classList.contains("desk-chat-stage") || !deskChatScroll || !deskResult || !threadHist) return;

  let deskLastPrompt = null;

  function sanitizeHandoffHtml(rawHtml) {
    const doc = new DOMParser().parseFromString(String(rawHtml || ""), "text/html");
    doc.body.querySelectorAll("script, iframe, object, embed, link, style, meta, base, template").forEach(n => n.remove());
    doc.body.querySelectorAll("*").forEach(el => {
      for (const attr of Array.from(el.attributes)) {
        const name = attr.name.toLowerCase();
        const val = attr.value.trim();
        if (name.startsWith("on") || name.startsWith("hx-on") || name === "srcdoc") {
          el.removeAttribute(attr.name);
        } else if (name === "href" || name === "src" || name === "action") {
          if (!isSafeMdUrl(val)) el.removeAttribute(attr.name);
        } else if (name === "hx-get" || name === "hx-post") {
          let ok = false;
          try {
            const parsed = new URL(val, window.location.origin);
            ok = parsed.origin === window.location.origin && /^\/ui(?:\/|\?|$)/.test(parsed.pathname);
          } catch {}
          if (!ok) el.removeAttribute(attr.name);
        } else if (name === "hx-put" || name === "hx-patch" || name === "hx-delete") {
          el.removeAttribute(attr.name);
        }
      }
    });
    return doc.body.innerHTML;
  }

  function enterDeskChatMode(titleCandidate = "") {
    deskStage.classList.add("is-chat-active");
    deskChatScroll.hidden = false;
    if (newChatBtn) newChatBtn.hidden = false;
    const pop = document.getElementById("presearch-popular-docs");
    if (pop) pop.hidden = true;
    if (threadTitleEl && threadTitleEl.hidden && titleCandidate) {
      const clean = String(titleCandidate).trim();
      if (clean) {
        threadTitleEl.textContent = clean.length > 28 ? `${clean.slice(0, 28)}…` : clean;
        threadTitleEl.hidden = false;
      }
    }
  }

  function scrollDeskToLatest() {
    requestAnimationFrame(() => {
      deskChatScroll.scrollTop = deskChatScroll.scrollHeight;
    });
  }

  function updateThreadBannerCount() {
    if (!threadBanner || threadBanner.hidden) return;
    const histCount = threadHist.querySelectorAll(":scope > .desk-thread-turn").length;
    const curHasTurn = Boolean(deskResult.querySelector(".result-section, .gw-msg-user-row"));
    const total = histCount + (curHasTurn ? 1 : 0);
    if (threadBannerText) {
      threadBannerText.textContent = `위젯에서 이어진 대화 (${total}건) · 아래 입력창에서 바로 추가 검색·질문을 이어갈 수 있습니다.`;
    }
  }

  function hydrateRestoredContainer(el) {
    hydrateMarkdown(el);
    buildDocToc(el);
    el.querySelectorAll("[data-ask-doc], [data-qa-suggestion]").forEach(btn => {
      btn.hidden = false;
    });
    if (window.htmx?.process) {
      el.querySelectorAll("[hx-get], [hx-post]").forEach(node => window.htmx.process(node));
    }
  }

  function archiveCurrentDeskResult() {
    if (!deskResult.querySelector(".result-section")) return;
    const turn = document.createElement("div");
    turn.className = "desk-thread-turn stack";
    while (deskResult.firstChild) {
      const node = deskResult.firstChild;
      if (node.id === "ui-citation") node.removeAttribute("id");
      node.querySelectorAll?.("#ui-citation").forEach(c => c.removeAttribute("id"));
      turn.appendChild(node);
    }
    threadHist.appendChild(turn);
    threadHist.hidden = false;
  }

  function showDeskPendingState(promptObj) {
    deskResult.replaceChildren();
    if (promptObj && promptObj.text) {
      deskResult.appendChild(buildGwUserBubble(promptObj));
    }
    const loader = document.createElement("div");
    loader.className = "gw-msg-loading";
    loader.setAttribute("role", "status");
    const statusText = promptObj?.mode === "ask"
      ? "사내 공식 규정 근거를 확인하고 답변을 정리하고 있습니다..."
      : (promptObj?.mode === "doc"
        ? "문서 원문을 불러오고 있습니다..."
        : "사내 문서와 용어를 검색하고 있습니다...");
    loader.innerHTML = `
      <div class="gw-loading-head">
        <span class="gw-dots" aria-hidden="true"><span></span><span></span><span></span></span>
        <span>${escapeMdHtml(statusText)}</span>
      </div>
      <div class="gw-skeleton-line" style="width:88%"></div>
      <div class="gw-skeleton-line" style="width:66%"></div>`;
    deskResult.appendChild(loader);
    scrollDeskToLatest();
  }

  /* Restore handed-off groupware/floating widget conversation into thread workspace */
  try {
    const raw = sessionStorage.getItem(GW_HANDOFF_KEY);
    if (raw) {
      sessionStorage.removeItem(GW_HANDOFF_KEY);
      const handoff = JSON.parse(raw);
      if (handoff && Date.now() - Number(handoff.ts || 0) < 10 * 60 * 1000) {
        const turns = Array.isArray(handoff.turns) ? handoff.turns.filter(Boolean) : [];
        const mode = handoff.mode === "ask" ? "ask" : "search";
        setDeskMode(mode);
        if (handoff.draft) {
          if (mode === "ask" && questionInput) questionInput.value = handoff.draft;
          else if (keywordInput) keywordInput.value = handoff.draft;
        }
        if (turns.length) {
          document.body.dataset.deskThreadActive = "true";
          enterDeskChatMode("위젯에서 이어진 대화");
          turns.slice(0, -1).forEach(html => {
            const turnEl = document.createElement("div");
            turnEl.className = "desk-thread-turn stack";
            turnEl.innerHTML = sanitizeHandoffHtml(html);
            threadHist.appendChild(turnEl);
          });
          threadHist.hidden = turns.length <= 1;
          deskResult.innerHTML = sanitizeHandoffHtml(turns[turns.length - 1]);
          hydrateRestoredContainer(threadHist);
          hydrateRestoredContainer(deskResult);
          if (threadBanner) threadBanner.hidden = false;
          updateThreadBannerCount();
          scrollDeskToLatest();
        }
      }
    }
  } catch {}

  document.addEventListener("htmx:beforeRequest", event => {
    const elt = event.detail.elt;
    if (!elt) return;
    if (elt === deskSearchForm || elt === deskQaForm) {
      const isAsk = elt === deskQaForm;
      const text = ((isAsk ? questionInput?.value : keywordInput?.value) || "").trim();
      deskLastPrompt = text ? { mode: isAsk ? "ask" : "search", text } : null;
      enterDeskChatMode(text);
      archiveCurrentDeskResult();
      showDeskPendingState(deskLastPrompt);
    } else if (deskChatScroll.contains(elt) && event.detail.target === deskResult) {
      enterDeskChatMode();
      archiveCurrentDeskResult();
      deskLastPrompt = null;
      showDeskPendingState({ mode: "doc", text: "" });
    }
  });

  document.addEventListener("htmx:afterRequest", event => {
    const elt = event.detail.elt;
    if ((elt === deskSearchForm || elt === deskQaForm) && event.detail.successful) {
      if (elt === deskQaForm && questionInput) questionInput.value = "";
      if (elt === deskSearchForm && keywordInput) keywordInput.value = "";
    }
  });

  document.addEventListener("htmx:afterSwap", event => {
    if (event.detail.target !== deskResult) return;
    enterDeskChatMode(deskLastPrompt?.text || "");
    if (deskLastPrompt && deskLastPrompt.text) {
      deskResult.prepend(buildGwUserBubble(deskLastPrompt));
      deskLastPrompt = null;
    }
    updateThreadBannerCount();
    const cite = deskResult.querySelector("#ui-citation");
    if (!cite) {
      requestAnimationFrame(() => {
        deskChatScroll.scrollTop = Math.max(0, deskResult.offsetTop - 16);
      });
    }
  });
})();

/* ==========================================================================
 * Guest Public Portal — Static Category Tile Collection & Article Viewer
 * (ZERO embedding/search API calls when browsing static public docs;
 *  top search bar independently runs real D-grade hybrid embedding search!)
 * ========================================================================== */
const staticViewer = document.getElementById("guest-static-viewer");
if (staticViewer) {
  const defaultDocs = document.getElementById("guest-default-docs");
  const liveResult = document.getElementById("ui-result");
  const rawLogoSrc = staticViewer.dataset.logo || "/ui/static/images/question-desk-mascot-logo.png";
  const rawLoginUrl = staticViewer.dataset.loginUrl || "/login";
  const logoSrc = isSafeMdUrl(rawLogoSrc) ? rawLogoSrc : "/ui/static/images/question-desk-mascot-logo.png";
  const loginUrl = isSafeMdUrl(rawLoginUrl) ? rawLoginUrl : "/login";

  function escHtml(v) {
    return escapeMdHtml(v);
  }

  const STATIC_PUBLIC_CATALOG = {
    bi: {
      title: "BI · 브랜드 가이드라인",
      desc: "공식 로고 사용 원칙, 전용 컬러 시스템, 서체 및 대외 홍보물 적용 기준을 안내합니다.",
      team: "브랜드디자인팀",
      updated: "2026.12.01",
      groups: [
        {
          heading: "로고 · 심볼 사용 원칙",
          articles: [
            {
              id: "bi-logo",
              title: "공식 BI 로고 · 시그니처 사용 가이드",
              summary: "최소 여백(Clear Space), 최소 크기 및 라이트·다크 배경 대비 적용 기준입니다.",
              showSignature: true,
              download: { name: "업무톡_BI_공식패키지_v2.zip", meta: "SVG · PNG · 인쇄용 AI · 브랜드 가이드 PDF 포함 (12.4 MB)" },
              sections: [
                { h: "1. 공식 시그니처 및 최소 여백 규정", p: "공식 BI 로고는 브랜드 신뢰도를 대표하는 핵심 시각 자산입니다. 모든 웹·인쇄 매체에서 로고 가독성과 독립성을 유지하기 위해 심볼 높이의 50% 이상을 최소 여백(Clear Space)으로 확보해야 합니다." },
                { h: "2. 사용 금지 규정", p: "로고의 가로·세로 비율을 임의로 늘리거나 기울여 변형하지 않으며, 지정된 전용 컬러(#2563EB · #111827 · #FFFFFF) 외 임의 색상·그라데이션을 적용하지 않습니다. 복잡한 사진 위에 보호 영역 없이 배치하는 것도 금지됩니다." },
                { h: "3. 최소 크기 및 배경 대비 기준", p: "디지털 매체 기준 가로 88px 이상, 인쇄 매체 기준 가로 24mm 이상을 유지하며, 배경과 로고의 명도 대비는 WCAG AA 기준(4.5:1 이상)을 준수합니다." },
              ],
            },
            {
              id: "bi-wordmark",
              title: "워드마크 · 영문 로고 조합 및 금지 규정",
              summary: "임의 비율 변형, 색상 왜곡, 비승인 그래픽 결합 등 BI 사용 시 금지 항목입니다.",
              sections: [
                { h: "1. 가로형 · 세로형 시그니처 조합 원칙", p: "국문 '업무톡' 및 영문 'UPMUTOK' 워드마크는 배포된 원본 파일 비율 그대로만 사용하며 자간·장평을 임의로 수정하지 않습니다." },
                { h: "2. 사용 금지 사례", p: "임의 그라데이션·그림자 효과 추가, 지정 외 색상 적용, 회전·기울임 변형, 복잡한 사진 위에 보호 여백 없이 배치하는 행위를 금지합니다." },
              ],
            },
            {
              id: "bi-package",
              title: "대외 행사 · 언론 배포용 BI·CI 로고 패키지 다운로드",
              summary: "SVG · PNG · AI 공식 배포 파일 및 언론·대외 행사 사용 시 준수 원칙입니다.",
              download: { name: "업무톡_언론행사_로고팩_v2.zip", meta: "고해상도 PNG · 벡터 SVG · 인쇄용 AI 포함 (8.6 MB)" },
              sections: [
                { h: "1. 공식 배포 패키지 사용 범위", p: "언론 보도자료, 컨퍼런스 후원 배너, 공식 파트너십 소개서에 한해 사전 안내된 원본 파일 그대로 사용할 수 있습니다." },
                { h: "2. 브랜드팀 사전 검수 안내", p: "공동 마케팅 제작물이나 옥외 인쇄물에는 행사 3영업일 전까지 브랜드디자인팀의 최종 시안 확인을 거칩니다." },
              ],
            },
          ],
        },
        {
          heading: "전용 컬러 · 서체 · 홍보물 기준",
          articles: [
            {
              id: "bi-color",
              title: "전용 브랜드 컬러 시스템 및 웹·인쇄 색상 코드",
              summary: "HEX · RGB · CMYK 표준 브랜드 팔레트와 접근성 명도 대비 적용 기준입니다.",
              sections: [
                { h: "1. 핵심 컬러 팔레트 (90/9/1 절제 원칙)", p: "Primary Text #111827 (Carbon), Surface #FFFFFF / #F8F9FB, Brand Accent #2563EB (Single Accent Blue)를 표준 팔레트로 사용합니다." },
                { h: "2. 상태 컬러 사용 범위", p: "성공(#15803D), 주의(#B45309), 위험(#B91C1C) 색상은 상태 표시 점(6px) 및 필수 경고 영역에만 제한적으로 사용합니다." },
              ],
            },
            {
              id: "bi-typo",
              title: "공식 국·영문 서체 및 발표자료 레이아웃 가이드",
              summary: "제목·본문 타이포그래피 위계와 대외 발표자료 표지 서식 안내입니다.",
              sections: [
                { h: "1. 표준 서체 위계", p: "국문은 Pretendard / Apple SD Gothic Neo, 영문·숫자는 Inter / 시스템 산세리프를 사용하며 본문 행간은 1.6 이상을 유지합니다." },
              ],
            },
            {
              id: "bi-partner-logo",
              title: "협력사 · 파트너 공동 마케팅 로고 표기 기준",
              summary: "공동 브랜드 배치 비율, 문구 표기 기준 및 사전 검수 문의 절차입니다.",
              sections: [
                { h: "1. 공동 로고 배치 비율", p: "파트너 로고와 병기할 때 시각적 높이 균형을 1:1로 맞추며 중앙 구분선(|) 좌우에 심볼 높이의 50% 이상 간격을 확보합니다." },
              ],
            },
          ],
        },
      ],
    },
    company: {
      title: "회사 소개 및 조직 안내",
      desc: "기업 비전, 핵심 사업 영역, 본부·팀 구성 및 오피스 방문 안내입니다.",
      team: "경영기획팀",
      updated: "2026.11.20",
      groups: [
        {
          heading: "기업 개요 및 조직",
          articles: [
            {
              id: "co-vision",
              title: "기업 비전 및 핵심 사업 영역",
              summary: "(주)오피스 만렙들의 미션, 주요 엔터프라이즈 제품군 및 고객 가치 소개입니다.",
              sections: [
                { h: "1. 미션과 비전", p: "(주)오피스 만렙들은 사내 규정과 업무 지식을 누구나 근거 원문과 함께 즉시 찾을 수 있도록 돕는 엔터프라이즈 지식 플랫폼을 개발·운영합니다." },
                { h: "2. 핵심 사업 축", p: "사내 규정 하이브리드 검색·근거 인용 AI 어시스턴트, 그룹웨어 연동 위젯, 부서별 열람 권한 문서 관리 시스템을 제공합니다." },
              ],
            },
            {
              id: "co-org",
              title: "본부 · 팀 조직 구성 및 담당 업무",
              summary: "전사 공통, 경영운영, 인사·노무, 재무, 개발·보안 본부별 역할 안내입니다.",
              sections: [
                { h: "1. 주요 조직 구성", p: "경영지원본부(경영운영팀·인사팀·재무팀), 프로덕트본부(플랫폼개발팀·AI검색팀·디자인팀), 보안·운영본부(정보보안팀·지식운영팀)으로 구성됩니다." },
              ],
            },
            {
              id: "co-visit",
              title: "본사 오피스 위치 및 외부 방문객 안내",
              summary: "오피스 교통편, 방문 출입증 발급 절차 및 공용 회의실 이용 안내입니다.",
              sections: [
                { h: "1. 방문 사전 등록", p: "외부 방문객은 담당 임직원 사전 등록 후 1층 안내데스크에서 신분증 확인 및 일일 출입증을 발급받아 입장하실 수 있습니다." },
              ],
            },
          ],
        },
      ],
    },
    recruit: {
      title: "채용 · 온보딩 안내",
      desc: "채용 전형 절차, 입사 전 준비 서류 및 신규 입사자 기본 일정을 안내합니다.",
      team: "인사팀",
      updated: "2026.12.01",
      groups: [
        {
          heading: "채용 전형 및 입사 준비",
          articles: [
            {
              id: "rec-process",
              title: "채용 전형 절차 및 진행 일정 안내",
              summary: "서류 전형, 직무 인터뷰, 컬처핏 면접 및 최종 처우 협의 단계 안내입니다.",
              sections: [
                { h: "1. 전형 단계", p: "지원서 접수 → 서류 검토(영업일 5일 이내 회신) → 직무 인터뷰 → 컬처핏 인터뷰 → 처우 협의 및 최종 합격 순으로 진행됩니다." },
              ],
            },
            {
              id: "rec-docs",
              title: "입사 전 필수 제출 서류 체크리스트",
              summary: "최종 합격 후 입사일 전까지 준비해야 하는 기본 서류 목록입니다.",
              sections: [
                { h: "1. 기본 제출 서류", p: "주민등록등본(최근 3개월 이내), 최종학력 졸업증명서, 경력증명서(해당자), 급여 계좌 사본, 증명사진 파일을 입사 3영업일 전까지 인사팀에 제출합니다." },
              ],
            },
            {
              id: "rec-week1",
              title: "신규 입사자 입사 첫 주 온보딩 일정",
              summary: "장비 지급, 사내 계정 활성화, 그룹웨어·업무톡 안내 및 멘토 배정 일정입니다.",
              sections: [
                { h: "1. 첫 주 주요 일정", p: "1일차: 노트북·출입증 수령 및 계정 활성화 / 2~3일차: 전사 보안·복무 오리엔테이션 / 4~5일차: 소속 팀 OJT 멘토 미팅 및 업무 가이드 확인." },
              ],
            },
          ],
        },
      ],
    },
    privacy: {
      title: "개인정보 처리방침",
      desc: "임직원 및 방문자 개인정보 수집·보관·파기 원칙과 문의처를 확인합니다.",
      team: "정보보호팀",
      updated: "2026.11.15",
      groups: [
        {
          heading: "수집 · 보유 · 파기 원칙",
          articles: [
            {
              id: "priv-collect",
              title: "개인정보 수집 항목 및 이용 목적",
              summary: "채용 지원자, 방문객 및 서비스 문의 시 최소 수집 원칙 안내입니다.",
              sections: [
                { h: "1. 최소 수집 원칙", p: "회사는 목적 달성에 필요한 최소한의 개인정보만 수집하며, 법령상 의무 또는 정보주체의 명시적 동의 없이 제3자에게 제공하지 않습니다." },
              ],
            },
            {
              id: "priv-destroy",
              title: "개인정보 보유 기간 및 안전한 파기 절차",
              summary: "보유 기간 경과 또는 목적 달성 시 전자·종이 문서 파기 기준입니다.",
              sections: [
                { h: "1. 파기 방법", p: "전자적 파일은 복구 불가능한 기술적 방법으로 영구 삭제하며, 종이 문서는 분쇄기로 파쇄하거나 소각 처리합니다." },
              ],
            },
          ],
        },
      ],
    },
    ethics: {
      title: "윤리강령 · 정보보호 수칙",
      desc: "기업 윤리 강령 및 대외 정보보호 기본 준수 사항을 열람할 수 있습니다.",
      team: "준법경영팀",
      updated: "2026.11.01",
      groups: [
        {
          heading: "윤리 경영 및 대외 보안",
          articles: [
            {
              id: "eth-code",
              title: "기업 윤리 강령 및 공정거래 준수 원칙",
              summary: "투명 경영, 이해충돌 방지 및 협력사 상생 기본 원칙 안내입니다.",
              sections: [
                { h: "1. 윤리 경영 기본 원칙", p: "모든 임직원과 협력사는 법규를 준수하고 공정·투명한 거래 질서를 확립하며, 어떠한 형태의 부당 이익 수수나 차별 행위도 허용하지 않습니다." },
              ],
            },
            {
              id: "eth-sec",
              title: "대외 정보보호 기본 준수 수칙",
              summary: "외부 협업 시 기밀 정보 보호, 문서 반출 금지 및 보안 서약 기준입니다.",
              sections: [
                { h: "1. 공개 문서 외 반출 금지", p: "대외 공개로 명시된 문서 외의 사내 내부 자료는 사전 서면 승인 없이 외부 전송·저장·공유할 수 없습니다." },
              ],
            },
          ],
        },
      ],
    },
    forms: {
      title: "표준 서식 · 공개 자료실",
      desc: "대외 협력 및 일반 업무 참고용으로 제공되는 공개 문서 양식 모음입니다.",
      team: "경영운영팀",
      updated: "2026.11.28",
      groups: [
        {
          heading: "대외 협력 표준 양식",
          articles: [
            {
              id: "form-visit",
              title: "외부 방문객 출입 신청 및 보안 서약서 양식",
              summary: "협력사·외부 미팅 방문 시 작성하는 표준 출입·보안 서약 양식 안내입니다.",
              download: { name: "외부방문객_출입신청_보안서약서.docx", meta: "표준 Word 서식 (42 KB)" },
              sections: [
                { h: "1. 제출 절차", p: "방문 예정일 1영업일 전까지 사내 담당자에게 신청서를 전달하면 1층 안내데스크에 사전 등록됩니다." },
              ],
            },
            {
              id: "form-bi",
              title: "대외 행사 · 언론 배포용 BI·CI 사용 승인 신청 안내",
              summary: "공동 마케팅, 보도자료, 외부 발표 시 로고 사용 검수 요청 방법입니다.",
              sections: [
                { h: "1. 사전 검수 기준", p: "BI 가이드라인에 따라 제작된 시안을 행사 3영업일 전까지 브랜드디자인팀 공식 이메일로 송부해 검수를 받습니다." },
              ],
            },
          ],
        },
      ],
    },
    partner: {
      title: "협력사 · 파트너 가이드",
      desc: "협력사 출입 신청, 보안 서약 절차 및 기본 협업 가이드를 제공합니다.",
      team: "대외협력팀",
      updated: "2026.11.25",
      groups: [
        {
          heading: "출입 · 보안 · 협업 절차",
          articles: [
            {
              id: "part-access",
              title: "협력사 상주·방문 출입 신청 및 보안 서약 절차",
              summary: "외부 프로젝트 인력 투입 전 출입증 발급과 보안 서약 제출 절차입니다.",
              sections: [
                { h: "1. 사전 등록 기준", p: "상주 인력은 투입 3영업일 전까지 담당 부서를 통해 출입 권한과 보안 서약서를 접수해야 합니다." },
              ],
            },
            {
              id: "part-bill",
              title: "세금계산서 발행 및 대금 정산 일정 안내",
              summary: "협력사 세금계산서 발행 마감일, 필수 기재 항목 및 송금 일정 안내입니다.",
              sections: [
                { h: "1. 발행 마감 및 정산 주기", p: "전자세금계산서는 익월 10일 이전까지 지정 회계 이메일로 발행하며 검수 완료 건은 정기 송금일에 일괄 지급합니다." },
              ],
            },
          ],
        },
      ],
    },
    ci: {
      title: "CI 로고 · 디자인 에셋",
      desc: "공식 심볼 마크, 워드마크 다운로드 및 대외 사용 금지 규정 안내입니다.",
      team: "브랜드디자인팀",
      updated: "2026.12.01",
      groups: [
        {
          heading: "공식 심볼 · 에셋 패키지",
          articles: [
            {
              id: "ci-symbol",
              title: "공식 심볼 마크 및 마스코트 사용 원칙",
              summary: "웹·모바일 앱 아이콘, 사내 인쇄물, 대외 배너용 공식 심볼 에셋 규격입니다.",
              showSignature: true,
              download: { name: "오피스만렙들_CI_에셋팩_v2.zip", meta: "심볼 SVG · 파비콘 · 투명 PNG 세트 (9.8 MB)" },
              sections: [
                { h: "1. 심볼 단독 사용 기준", p: "파비콘, 앱 아이콘, 소셜 프로필 등 가로 48px 이하 공간에서만 심볼 마크 단독 배치를 허용합니다." },
              ],
            },
            {
              id: "ci-ban",
              title: "CI · 디자인 에셋 대외 사용 금지 규정",
              summary: "무단 재가공, 비공식 굿즈 제작 및 2차 배포 금지 기준 안내입니다.",
              sections: [
                { h: "1. 무단 변형 금지", p: "당사 서면 승인 없이 심볼·마스코트를 재가공하거나 상업적 판촉물에 사용하는 것을 금지합니다." },
              ],
            },
          ],
        },
      ],
    },
    faq: {
      title: "자주 묻는 질문 (FAQ)",
      desc: "사내 계정 발급 절차, 로그인 문의 및 공개 문서 이용 방법입니다.",
      team: "지식운영팀",
      updated: "2026.12.01",
      groups: [
        {
          heading: "계정 발급 및 포털 이용",
          articles: [
            {
              id: "faq-account",
              title: "사내 임직원 계정은 어떻게 발급받나요?",
              summary: "신규 입사자 계정 등록 요청부터 관리자 승인까지 발급 절차 안내입니다.",
              sections: [
                { h: "1. 부서장 등록 및 관리자 승인", p: "소속 부서장이 부서 관리 화면에서 팀원을 등록하면 전사 관리자 승인 후 바로 로그인할 수 있습니다." },
              ],
            },
            {
              id: "faq-scope",
              title: "비회원 공개 포털과 임직원 워크스페이스의 차이는 무엇인가요?",
              summary: "대외 공개 문서 열람 범위와 로그인 후 이용 가능한 사내 규정·AI 기능 안내입니다.",
              sections: [
                { h: "1. 열람 범위 구분", p: "공개 문서 포털에서는 대외 공개된 가이드와 공지 문서를 검색·열람할 수 있으며, 사내 전용 규정 검색과 AI 어시스턴트는 임직원 로그인 후 권한에 따라 제공됩니다." },
              ],
            },
          ],
        },
      ],
    },
  };

  function flattenTopicArticles(topic) {
    return (topic.groups || []).flatMap(g => g.articles || []);
  }

  function showStaticHome() {
    staticViewer.hidden = true;
    staticViewer.innerHTML = "";
    if (liveResult) liveResult.innerHTML = "";
    if (defaultDocs) defaultDocs.hidden = false;
  }

  function renderStaticTopic(topicKey) {
    const topic = STATIC_PUBLIC_CATALOG[topicKey];
    if (!topic) return;
    const allArts = flattenTopicArticles(topic);
    if (defaultDocs) defaultDocs.hidden = true;
    if (liveResult) liveResult.innerHTML = "";
    staticViewer.hidden = false;
    staticViewer.innerHTML = `
      <div class="guest-results-wrap" style="margin:0 auto;gap:18px">
        <div class="row row-between">
          <div class="breadcrumbs">
            <button type="button" class="guest-nav-link" data-static-home>전체 공개 문서</button>
            <svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>
            <strong>${escHtml(topic.title)}</strong>
          </div>
          <button type="button" class="btn btn-sm btn-secondary" data-static-home>← 전체 목록으로</button>
        </div>
        <div>
          <h2 style="margin:0 0 4px;font-size:22px;font-weight:800">${escHtml(topic.title)}</h2>
          <p class="small" style="margin:0">${escHtml(topic.desc)} · ${escHtml(topic.team)} · 총 ${allArts.length}개 공개 문서</p>
        </div>
        ${(topic.groups || []).map(grp => `
          <section class="stack" style="gap:8px">
            <div class="row row-between" style="padding:0 2px">
              <strong style="font-size:14px">${escHtml(grp.heading)}</strong>
              <span class="small">${grp.articles.length}개 문서</span>
            </div>
            <div class="guest-result-card">
              ${grp.articles.map(a => `
                <button type="button" class="guest-result-row" data-static-article="${escHtml(topicKey)}:${escHtml(a.id)}">
                  <div>
                    <div class="guest-result-title">${escHtml(a.title)}</div>
                    <div class="guest-result-desc">${escHtml(a.summary)}</div>
                  </div>
                  <svg class="ico ico-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>
                </button>`).join("")}
            </div>
          </section>`).join("")}
      </div>`;
  }

  function renderStaticArticle(topicKey, articleId) {
    const topic = STATIC_PUBLIC_CATALOG[topicKey];
    if (!topic) return;
    const allArts = flattenTopicArticles(topic);
    const art = allArts.find(a => a.id === articleId) || allArts[0];
    if (defaultDocs) defaultDocs.hidden = true;
    if (liveResult) liveResult.innerHTML = "";
    staticViewer.hidden = false;
    staticViewer.innerHTML = `
      <div class="stack" style="gap:16px">
        <div class="row row-between">
          <div class="breadcrumbs">
            <button type="button" class="guest-nav-link" data-static-home>전체 공개 문서</button>
            <svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>
            <button type="button" class="guest-nav-link" data-static-tile="${escHtml(topicKey)}">${escHtml(topic.title)}</button>
            <svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>
            <strong>${escHtml(art.title)}</strong>
          </div>
          <button type="button" class="btn btn-sm btn-secondary" data-static-tile="${escHtml(topicKey)}">← ${escHtml(topic.title)} 목록</button>
        </div>
        <div class="guest-article-grid">
          <article class="panel panel-padded stack" style="gap:16px">
            <div>
              <h2 style="margin:0 0 6px;font-size:22px;font-weight:800;letter-spacing:-0.02em">${escHtml(art.title)}</h2>
              <div class="small">${escHtml(topic.team)} · 최종 업데이트 ${escHtml(topic.updated)} · 대외 공개 가이드</div>
            </div>
            <hr class="hairline">
            ${art.showSignature ? `
              <div class="sig-preview-grid">
                <div class="sig-card is-light">
                  <div class="row" style="gap:8px"><span class="brand-logo-box"><img src="${escHtml(logoSrc)}" alt=""></span><strong>업무톡</strong></div>
                  <span class="small">라이트 배경 기본형 (권장 · #111827)</span>
                </div>
                <div class="sig-card is-dark">
                  <div class="row" style="gap:8px"><span class="brand-logo-box"><img src="${escHtml(logoSrc)}" alt=""></span><strong>업무톡</strong></div>
                  <span class="small" style="color:#d1d5db">다크 배경 반전형 (#FFFFFF)</span>
                </div>
              </div>` : ""}
            ${art.sections.map((s, idx) => `
              <div class="stack" id="pub-sec-${idx}" style="gap:6px">
                <h3 style="margin:0;font-size:15px;font-weight:700">${escHtml(s.h)}</h3>
                <p style="margin:0;color:var(--text-secondary);line-height:1.7">${escHtml(s.p)}</p>
              </div>`).join("")}
            ${art.download ? `
              <div class="callout row row-between" style="background:var(--surface-bg);border-color:var(--border-subtle)">
                <div>
                  <strong>${escHtml(art.download.name)}</strong>
                  <div class="small">${escHtml(art.download.meta)}</div>
                </div>
                <button type="button" class="btn btn-sm btn-secondary" disabled title="공개 배포 파일 저장소 연동 예정">패키지 다운로드 <span class="badge-soon" style="margin-left:4px">미연동</span></button>
              </div>` : ""}
            <div class="row row-between" style="padding-top:12px;border-top:1px solid var(--border-subtle)">
              <span class="small">이 문서가 도움이 되었나요?</span>
              <div class="row" style="gap:6px">
                <button type="button" class="btn btn-sm btn-secondary" data-static-helpful="yes">도움이 됐어요</button>
                <button type="button" class="btn btn-sm btn-ghost" disabled title="외부 문의 접수 API 미연동">추가 안내 문의</button>
              </div>
            </div>
          </article>
          <aside class="stack">
            <div class="panel panel-padded stack" style="gap:6px">
              <strong style="font-size:13px">이 문서의 목차</strong>
              ${art.sections.map((s, idx) => `
                <a class="toc-link" href="#pub-sec-${idx}">${escHtml(s.h)}</a>`).join("")}
            </div>
            <div class="panel panel-padded stack" style="gap:6px">
              <strong style="font-size:13px">같은 카테고리의 문서</strong>
              ${allArts.map(other => `
                <button type="button" class="btn btn-ghost btn-wide" style="justify-content:flex-start;text-align:left;${other.id === art.id ? "background:var(--surface-shell);font-weight:700" : ""}" data-static-article="${escHtml(topicKey)}:${escHtml(other.id)}">${escHtml(other.title)}</button>`).join("")}
              <hr class="hairline">
              <button type="button" class="btn btn-secondary btn-wide" data-static-tile="${escHtml(topicKey)}">${escHtml(topic.title)} 목록 보기</button>
            </div>
            <div class="panel panel-padded stack" style="gap:8px;background:var(--surface-shell)">
              <strong style="font-size:13px">임직원 전용 규정 안내</strong>
              <p class="small" style="margin:0">사내 규정 검색과 AI 어시스턴트는 임직원 계정으로 로그인 후 이용하실 수 있습니다.</p>
              <a class="btn btn-primary btn-sm btn-wide" href="${escHtml(loginUrl)}">임직원 로그인 ↗</a>
            </div>
          </aside>
        </div>
      </div>`;
  }

  document.addEventListener("click", event => {
    const helpBtn = event.target.closest("[data-static-helpful]");
    if (helpBtn) {
      helpBtn.textContent = "의견 감사합니다 ✓";
      helpBtn.disabled = true;
      return;
    }
    const homeBtn = event.target.closest("[data-static-home]");
    if (homeBtn) {
      showStaticHome();
      return;
    }
    const tileBtn = event.target.closest("[data-static-tile]");
    if (tileBtn) {
      renderStaticTopic(tileBtn.dataset.staticTile);
      return;
    }
    const artBtn = event.target.closest("[data-static-article]");
    if (artBtn) {
      const [tk, aid] = (artBtn.dataset.staticArticle || "").split(":");
      renderStaticArticle(tk, aid);
    }
  });
}
