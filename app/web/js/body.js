import { icon } from "./icons.js";

/* -------------------------------------------------------------------------- */
/* Sanitising and body folding                                                */
/* -------------------------------------------------------------------------- */

const FORBIDDEN_TAGS = [
  "script",
  "form",
  "input",
  "button",
  "textarea",
  "select",
  "option",
  "iframe",
  "object",
  "embed",
  "meta",
  "link",
  "base",
  "audio",
  "video",
  "svg",
  "math",
  "canvas",
  "template",
];

const PURIFY_CONFIG = {
  WHOLE_DOCUMENT: false,
  ADD_TAGS: ["style", "center", "font"],
  ADD_ATTR: [
    "target",
    "bgcolor",
    "background",
    "width",
    "height",
    "align",
    "valign",
    "cellpadding",
    "cellspacing",
    "border",
    "color",
    "face",
    "size",
    "role",
    "aria-hidden",
    "aria-label",
  ],
  FORBID_TAGS: FORBIDDEN_TAGS,
  FORBID_ATTR: ["srcset", "imagesrcset", "ping"],
  ALLOW_DATA_ATTR: false,
};

const BLOCK_TAGS = new Set([
  "P",
  "DIV",
  "LI",
  "UL",
  "OL",
  "TABLE",
  "TR",
  "TD",
  "SECTION",
  "ARTICLE",
  "ADDRESS",
  "BLOCKQUOTE",
  "PRE",
  "H1",
  "H2",
  "H3",
  "H4",
  "H5",
  "H6",
  "CENTER",
]);

const CLOSERS = [
  /^(best|kind|warm|warmest|many|with)\s+(regards|wishes)[,.!]?$/i,
  /^(regards|thanks|thank you|sincerely|cheers|best|take care|all the best|respectfully|yours|yours truly)[,.!]?$/i,
  /^(many thanks|thanks so much|thanks a lot|thanks again|much appreciated|appreciate it)[,.!]?$/i,
  /^sent from my (iphone|ipad|android|phone|mobile)[.!]?$/i,
  /^get outlook for (ios|android)[.!]?$/i,
];

const QUOTE_HINT =
  /(gmail_quote|gmail_extra|moz-cite-prefix|protonmail_quote|yahoo_quoted|zmail_quote|outlookmessageheader|divrplyfwdmsg|appendonsend|mail-editor-reference-message-container)/i;

const SIG_HINT =
  /(gmail_signature|moz-signature|protonmail_signature|yahoo_signature|(^|[\s_-])(signature|sig)([\s_-]|$))/i;

const DESIGN_TAGS =
  /<(img|table|style|link|video|svg|canvas|iframe|object|embed|picture|hr)\b[^>]*>/i;

const IMAGE_ALLOWANCES = new Set();

function escapeHtml(value) {
  return (value || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function textToHtml(text) {
  const paragraphs = String(text || "")
    .replace(/\r\n/g, "\n")
    .split(/\n{2,}/);
  return paragraphs
    .map((paragraph) => `<p>${escapeHtml(paragraph).replace(/\n/g, "<br>")}</p>`)
    .join("");
}

function expandConditionalComments(html) {
  return String(html || "")
    .replace(
      /<!--\s*\[if[^\]]*\]\s*>\s*<!--(?:\s*-->|>)([\s\S]*?)<!--\s*<!\[endif\]\s*-->/gi,
      "$1"
    )
    .replace(
      /<!--\s*\[if[^\]]*\]\s*>(?!\s*<!--)[\s\S]*?<!\[endif\]\s*-->/gi,
      ""
    );
}

function purify(html) {
  if (!window.DOMPurify) {
    return `<pre style="white-space:pre-wrap;font:inherit">${escapeHtml(
      expandConditionalComments(html).replace(/<[^>]+>/g, " ")
    )}</pre>`;
  }
  const clean = window.DOMPurify.sanitize(expandConditionalComments(html), {
    ...PURIFY_CONFIG,
    WHOLE_DOCUMENT: true,
    RETURN_DOM: true,
  });
  // DOMPurify moves style elements to the document head when it parses a
  // fragment as a whole document. Reattach them so the email keeps its CSS.
  const doc = clean.ownerDocument || clean;
  const headStyles = Array.from(doc.head?.querySelectorAll("style") || [])
    .map((style) => style.outerHTML)
    .join("");
  if (doc.body) return headStyles + doc.body.innerHTML;
  return headStyles + (clean.outerHTML || "");
}

function makeDocument(html) {
  const doc = document.implementation.createHTMLDocument("email");
  doc.body.innerHTML = html;
  return doc;
}

function visibleText(node) {
  if (!node) return "";
  const skip = new Set(["STYLE", "SCRIPT", "TITLE", "HEAD", "NOSCRIPT", "TEMPLATE"]);
  function walk(current) {
    if (!current) return "";
    if (current.nodeType === Node.TEXT_NODE) return current.nodeValue || "";
    if (current.nodeType !== Node.ELEMENT_NODE) return "";
    if (skip.has(current.tagName)) return "";
    if (current.tagName === "BR") return "\n";
    let text = "";
    for (const child of current.childNodes) text += walk(child);
    if (BLOCK_TAGS.has(current.tagName) && text && !text.endsWith("\n")) text += "\n";
    return text;
  }
  return walk(node)
    .replace(/\u00a0/g, " ")
    .replace(/[ \t]+/g, " ")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function containsMeaningfulContent(element) {
  return Boolean(visibleText(element)) || Boolean(element.querySelector("img"));
}

function elementList(root, selector) {
  return Array.from(root.querySelectorAll(selector));
}

function classAndId(element) {
  return `${element.className || ""} ${element.id || ""}`;
}

function findStrongSignature(body) {
  const candidates = [];
  for (const element of body.querySelectorAll("[class],[id],[data-smartmail]")) {
    if (element === body) continue;
    const marker = classAndId(element);
    const smart = element.getAttribute("data-smartmail") || "";
    if (SIG_HINT.test(marker) || /gmail_signature/i.test(smart)) {
      if (containsMeaningfulContent(element)) candidates.push(element);
    }
  }
  if (!candidates.length) return null;
  // Keep the outermost signature containers, then pick the last one in the body.
  const outermost = candidates.filter(
    (candidate) => !candidates.some((other) => other !== candidate && other.contains(candidate))
  );
  return outermost.length ? outermost[outermost.length - 1] : candidates[candidates.length - 1];
}

function signaturePrefixStart(strong) {
  if (!strong) return null;
  let node = strong.previousSibling;
  while (node) {
    if (node.nodeType === 3 && !String(node.nodeValue || "").trim()) {
      node = node.previousSibling;
      continue;
    }
    if (node.nodeType === 1 && node.tagName === "BR") {
      node = node.previousSibling;
      continue;
    }
    break;
  }
  if (
    node &&
    node.nodeType === 1 &&
    /signature[_-]?prefix/i.test(classAndId(node))
  ) {
    return node;
  }
  return strong;
}

function closestBlock(node, body) {
  let element = node.nodeType === 1 ? node : node.parentElement;
  if (!element) return null;
  const table = element.closest("table");
  if (table && body.contains(table) && table !== body) return table;
  while (element && element !== body) {
    if (BLOCK_TAGS.has(element.tagName)) return element;
    element = element.parentElement;
  }
  return null;
}

function prefixHasContent(body, boundary, doc) {
  try {
    const range = doc.createRange();
    range.setStart(body, 0);
    range.setEndBefore(boundary);
    const holder = doc.createElement("div");
    holder.appendChild(range.cloneContents());
    return containsMeaningfulContent(holder);
  } catch (error) {
    return false;
  }
}

function extractFrom(doc, body, boundary) {
  const range = doc.createRange();
  range.setStartBefore(boundary);
  range.setEnd(body, body.childNodes.length);
  const fragment = range.extractContents();
  const holder = doc.createElement("div");
  holder.appendChild(fragment);
  return holder.innerHTML;
}

function extractUntil(doc, body, start, end) {
  const range = doc.createRange();
  range.setStartBefore(start);
  if (end) range.setEndBefore(end);
  else range.setEnd(body, body.childNodes.length);
  const fragment = range.extractContents();
  const holder = doc.createElement("div");
  holder.appendChild(fragment);
  return holder.innerHTML;
}

function isBefore(first, second) {
  if (!first || !second) return false;
  return Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING);
}

function signatureScore(node) {
  const text = visibleText(node);
  let score = 0;
  if (/\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b/i.test(text)) score += 2;
  if (/(\+\d[\d\s().-]{7,}|\(\d{3}\)\s*\d{3}[-.]?\d{4}|\b\d{3}[-.]\d{3}[-.]\d{4}\b)/.test(text)) {
    score += 2;
  }
  if (/https?:\/\//i.test(text)) score += 1;
  if (/(linkedin|twitter|x\.com|instagram|facebook|github|youtube|threads\.net)/i.test(text)) {
    score += 1;
  }
  if (/(street|st\.|avenue|ave\.|road|rd\.|suite|floor|building|postal|zip|city|country)/i.test(text)) {
    score += 1;
  }
  if (node.querySelector("img")) score += 1;
  if (/\b(inc|llc|ltd|gmbh|corp|co\.)\b/i.test(text)) score += 1;
  if (text.length < 600) score += 1;
  return score;
}

function findCloserCandidate(body) {
  const blocks = elementList(
    body,
    "p,div,li,section,article,address,td,center,table"
  );
  let best = null;
  for (const block of blocks) {
    const text = visibleText(block);
    if (!text || text.length > 180) continue;
    const lines = text
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
    if (!lines.length) continue;
    const firstLine = lines[0].replace(/\s+/g, " ").toLowerCase();
    let matched = false;
    for (const closer of CLOSERS) {
      if (closer.test(firstLine) && lines.length <= 3) {
        matched = true;
        break;
      }
    }
    if (!matched) continue;
    const boundary = closestBlock(block, body);
    if (!boundary) continue;
    if (!best || isBefore(boundary, best)) best = boundary;
  }
  return best;
}

function findSeparatorCandidate(body) {
  const blocks = elementList(body, "p,div,address,center,table");
  let best = null;
  for (const block of blocks) {
    const text = visibleText(block);
    if (!text || text.length > 160) continue;
    const firstLine = text.split("\n")[0].trim();
    if (/^--\s?$/.test(firstLine) || /^--\s+\S/.test(firstLine)) {
      if (!best || isBefore(block, best)) best = block;
    }
  }
  return best;
}

function findInlineCloserBoundary(body) {
  const doc = body.ownerDocument;
  const total = visibleText(body).length;
  if (!total) return null;
  const walker = doc.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const raw = node.nodeValue || "";
    if (!raw.trim()) continue;
    const lines = raw.split(/\r?\n/);
    let offset = 0;
    for (const line of lines) {
      const trimmed = line.trim();
      if (trimmed) {
        const lower = trimmed.toLowerCase();
        const matched = CLOSERS.some((closer) => closer.test(lower));
        const lineStart = offset + Math.max(0, line.indexOf(trimmed));
        const previous = node.previousSibling;
        const atLineStart =
          lineStart === 0 &&
          (!previous ||
            previous.nodeName === "BR" ||
            (previous.nodeType === 1 &&
              /^(BR|DIV|P|SECTION|ARTICLE)$/.test(previous.nodeName)));
        if (matched && atLineStart) {
          const prefixRange = doc.createRange();
          prefixRange.setStart(body, 0);
          prefixRange.setEnd(node, lineStart);
          const holder = doc.createElement("div");
          holder.appendChild(prefixRange.cloneContents());
          const prefixLength = visibleText(holder).length;
          if (prefixLength / total >= 0.55) {
            const range = doc.createRange();
            range.setStart(node, lineStart);
            range.setEnd(body, body.childNodes.length);
            const fragment = range.extractContents();
            const wrapper = doc.createElement("div");
            wrapper.appendChild(fragment);
            body.appendChild(wrapper);
            return wrapper;
          }
        }
      }
      offset += line.length + 1;
    }
  }
  return null;
}

function findContactTail(body) {
  const leafBlocks = elementList(body, "p,div,address,table").filter((element) => {
    if (!containsMeaningfulContent(element)) return false;
    return !element.querySelector("p,div,address,table");
  });
  if (leafBlocks.length < 2) return null;
  const tail = leafBlocks.slice(-6);
  for (let index = Math.min(2, tail.length - 1); index < tail.length; index += 1) {
    const start = tail[index];
    const holder = body.ownerDocument.createElement("div");
    let cursor = start;
    while (cursor) {
      holder.appendChild(cursor.cloneNode(true));
      cursor = cursor.nextElementSibling;
    }
    const text = visibleText(holder);
    if (!text || text.length > 1200) continue;
    const score = signatureScore(holder);
    if (score >= 3 && prefixHasContent(body, start, body.ownerDocument)) {
      return closestBlock(start, body) || start;
    }
  }
  return null;
}

function findSignatureBoundary(body, options = {}) {
  const doc = body.ownerDocument;
  const strong = findStrongSignature(body);
  const closer = findCloserCandidate(body);
  const separator = findSeparatorCandidate(body);

  let chosen = null;
  if (strong) chosen = strong;
  if (closer && (!chosen || isBefore(closer, chosen))) {
    if (!strong || !strong.contains(closer)) chosen = closer;
  }
  if (separator && (!chosen || isBefore(separator, chosen))) {
    if (!strong || !strong.contains(separator)) chosen = separator;
  }

  if (!chosen && !strong && closer) {
    const text = visibleText(body);
    const prefixRange = doc.createRange();
    prefixRange.setStart(body, 0);
    prefixRange.setEndBefore(closer);
    const holder = doc.createElement("div");
    holder.appendChild(prefixRange.cloneContents());
    const prefixLength = visibleText(holder).length;
    const ratio = text.length ? prefixLength / text.length : 0;
    const score = signatureScore(closer);
    if (ratio < 0.55 && score < 2) chosen = null;
  }

  if (!chosen) chosen = findInlineCloserBoundary(body);
  if (!chosen) chosen = findContactTail(body);
  if (!chosen) return null;
  if (strong && (chosen === strong || strong.contains(chosen))) {
    chosen = signaturePrefixStart(strong);
  }
  if (!body.contains(chosen)) chosen = closestBlock(chosen, body);
  if (!chosen || chosen === body || !containsMeaningfulContent(chosen)) return null;
  if (!options.allowEmptyPrefix && !prefixHasContent(body, chosen, doc)) {
    return null;
  }
  return chosen;
}

function findQuoteBoundary(body, options = {}) {
  const doc = body.ownerDocument;
  const hinted = [];
  for (const element of body.querySelectorAll("[class],[id]")) {
    if (element === body) continue;
    if (
      QUOTE_HINT.test(classAndId(element)) &&
      containsMeaningfulContent(element)
    ) {
      hinted.push(element);
    }
  }
  const outermost = hinted.filter(
    (candidate) => !hinted.some((other) => other !== candidate && other.contains(candidate))
  );
  let chosen = outermost.length ? outermost[0] : null;

  const blocks = elementList(body, "p,div,section,article");
  for (const block of blocks) {
    if (block === body || !containsMeaningfulContent(block)) continue;
    const text = visibleText(block);
    if (!text || text.length > 700) continue;
    const lower = text.toLowerCase();
    const isWrote = /^on\s.+\bwrote:$/is.test(text) && text.length < 320;
    const isOriginal = /^-{2,}\s*original message\s*-{2,}$/i.test(text);
    const isOutlook =
      /^from:\s.+/is.test(text) &&
      /(^|\n)sent:\s/i.test(text) &&
      /(^|\n)to:\s/i.test(text) &&
      text.length < 700;
    const isRule = /^_{10,}$/.test(text);
    if (!(isWrote || isOriginal || isOutlook || isRule)) continue;
    const boundary = closestBlock(block, body);
    if (!boundary) continue;
    if (!chosen || isBefore(boundary, chosen)) chosen = boundary;
    break;
  }

  if (!chosen || !body.contains(chosen) || chosen === body) return null;
  if (!options.allowEmptyPrefix && !prefixHasContent(body, chosen, doc)) {
    return null;
  }
  return chosen;
}

function isForwardQuote(html) {
  if (!html) return false;
  const text = visibleText(makeDocument(html).body).trim();
  return (
    /^-{2,}\s*(?:forwarded|original) message\s*-{2,}/i.test(text) ||
    /^begin forwarded message:/i.test(text)
  );
}

function unwrapQuoteContainer(body, headerNode = null) {
  const hinted = Array.from(body.querySelectorAll("[class],[id]")).filter(
    (element) => QUOTE_HINT.test(classAndId(element))
  );
  if (!hinted.length) return;
  let target = null;
  if (headerNode) {
    target = hinted.find(
      (element) => element !== headerNode && element.contains(headerNode)
    );
  }
  if (!target) {
    target = hinted.find((element) => {
      let node = element;
      while (node && node !== body) {
        const parent = node.parentElement;
        if (!parent) return false;
        const siblings = Array.from(parent.children).filter(
          (sibling) => sibling !== node
        );
        if (siblings.length) return false;
        if (parent === body) return true;
        node = parent;
      }
      return false;
    });
  }
  if (!target || !target.parentNode) return;
  const parent = target.parentNode;
  while (target.firstChild) parent.insertBefore(target.firstChild, target);
  parent.removeChild(target);
}

function extractBefore(doc, body, boundary) {
  const range = doc.createRange();
  range.setStart(body, 0);
  range.setEndBefore(boundary);
  const fragment = range.extractContents();
  const holder = doc.createElement("div");
  holder.appendChild(fragment);
  return holder.innerHTML;
}

function parseHeaderFields(text) {
  const normalized = String(text || "")
    .replace(/\s+/g, " ")
    .trim();
  const fields = {};
  const labels = Array.from(
    normalized.matchAll(/\b(From|Date|Sent|To|Cc|Subject):\s*/gi)
  );
  if (labels.length >= 2) {
    for (let index = 0; index < labels.length; index += 1) {
      const match = labels[index];
      const key = match[1].toLowerCase();
      const start = match.index + match[0].length;
      const end =
        index + 1 < labels.length
          ? labels[index + 1].index
          : normalized.length;
      fields[key] = normalized.slice(start, end).trim();
    }
  }

  let from = fields.from || "";
  let date = fields.date || fields.sent || "";
  let subject = fields.subject || "";
  let to = fields.to || "";
  let cc = fields.cc || "";
  let fromName = "";
  let fromEmail = "";

  if (from) {
    const match = from.match(/^(.*?)\s*<([^>]+)>/);
    if (match) {
      fromName = match[1].trim().replace(/^["']|["']$/g, "");
      fromEmail = match[2].trim();
    } else if (/@/.test(from)) {
      fromEmail = from.trim();
    } else {
      fromName = from.trim();
    }
  }

  if (!from) {
    const on =
      normalized.match(
        /^On\s+(.+?),\s*([^,<]+?)\s*<([^>]+)>\s*wrote:/i
      ) ||
      normalized.match(
        /^On\s+(.+?)\s+([^,<]+?)\s*<([^>]+)>\s*wrote:/i
      );
    if (on) {
      date = on[1].trim();
      fromName = on[2].trim();
      fromEmail = on[3].trim();
    } else {
      const simple = normalized.match(/^On\s+(.+?)\s+wrote:/i);
      if (simple) date = simple[1].trim();
    }
  }

  return { fromName, fromEmail, date, subject, to, cc };
}

function prefixIsEmpty(body, element) {
  try {
    const doc = body.ownerDocument;
    const range = doc.createRange();
    range.setStart(body, 0);
    range.setEndBefore(element);
    const holder = doc.createElement("div");
    holder.appendChild(range.cloneContents());
    return !containsMeaningfulContent(holder);
  } catch (error) {
    return false;
  }
}

function findMessageHeader(body) {
  const candidates = [];
  const attr = body.querySelector(".gmail_attr");
  if (attr) candidates.push(attr);
  for (const element of body.querySelectorAll(
    "p,div,section,article"
  )) {
    if (!candidates.includes(element)) candidates.push(element);
  }
  for (const element of candidates) {
    const text = visibleText(element);
    if (!text || text.length > 1600) continue;
    const normalized = text.replace(/\s+/g, " ").trim();
    const isWrote =
      /^On\s.+\bwrote:/is.test(normalized) && normalized.length < 400;
    const isForwarded =
      /^-{2,}\s*(?:forwarded|original) message\s*-{2,}/i.test(normalized);
    const isFields =
      /\bFrom:\s*/i.test(normalized) &&
      /\b(?:Date|Sent):\s*/i.test(normalized) &&
      /\b(?:To|Subject):\s*/i.test(normalized);
    if (!(isWrote || isForwarded || isFields)) continue;
    const data = parseHeaderFields(normalized);
    const fieldText = [
      data.fromName,
      data.fromEmail,
      data.date,
      data.subject,
      data.to,
      data.cc,
    ]
      .filter(Boolean)
      .join(" ");
    if (normalized.length > fieldText.length + 240) continue;
    if (!prefixIsEmpty(body, element)) continue;
    return { node: element, data };
  }
  return null;
}

function parseForwardedChain(html) {
  const messages = [];
  let subjectFallback = "";
  let remaining = String(html || "");
  for (let guard = 0; guard < 40 && remaining; guard += 1) {
    const doc = makeDocument(remaining);
    const body = doc.body;
    const header = findMessageHeader(body);
    unwrapQuoteContainer(body, header ? header.node : null);
    if (header && header.node.parentNode) header.node.remove();
    unwrapQuoteContainer(body);

    const boundary = findQuoteBoundary(body, { allowEmptyPrefix: true });
    let messageHtml = "";
    let nextHtml = "";
    if (boundary) {
      messageHtml = extractBefore(doc, body, boundary);
      nextHtml = extractFrom(doc, body, boundary);
    } else {
      messageHtml = body.innerHTML;
    }

    const messageDoc = makeDocument(messageHtml);
    if (containsMeaningfulContent(messageDoc.body)) {
      const headerData = header ? header.data : {};
      if (headerData.subject) {
        subjectFallback = headerData.subject;
      } else if (subjectFallback) {
        headerData.subject = subjectFallback;
      }
      messages.push({
        header: headerData,
        html: messageHtml,
      });
    }
    if (!nextHtml || nextHtml === remaining) break;
    remaining = nextHtml;
  }
  return messages;
}

/* -------------------------------------------------------------------------- */
/* Image handling                                                             */
/* -------------------------------------------------------------------------- */

const TINY_GIF =
  "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";

function rewriteInlineImages(doc, message, token) {
  const attachments = Array.isArray(message.attachments) ? message.attachments : [];
  const byCid = new Map();
  attachments.forEach((attachment, index) => {
    if (!attachment.content_id) return;
    const url = `/api/inline?account=${encodeURIComponent(
      message.account_id
    )}&message=${encodeURIComponent(message.id)}&index=${index}&t=${encodeURIComponent(token)}`;
    byCid.set(attachment.content_id.toLowerCase(), url);
    byCid.set(attachment.content_id.toLowerCase().replace(/^cid:/, ""), url);
  });
  for (const image of doc.querySelectorAll("img[src]")) {
    const src = (image.getAttribute("src") || "").trim();
    if (!/^cid:/i.test(src)) continue;
    const key = src.slice(4).toLowerCase();
    const url = byCid.get(key);
    if (url) image.setAttribute("src", url);
    else image.removeAttribute("src");
  }
}

function removeTrackingPixels(doc) {
  for (const image of Array.from(doc.querySelectorAll("img"))) {
    const width = parseInt(image.getAttribute("width") || "0", 10);
    const height = parseInt(image.getAttribute("height") || "0", 10);
    const style = (image.getAttribute("style") || "").toLowerCase().replace(/\s+/g, "");
    const tinyStyle = /(width:1px|height:1px)/.test(style);
    if ((width && width <= 2) || (height && height <= 2) || tinyStyle) {
      const src = image.getAttribute("src") || "";
      if (!src.startsWith("data:")) image.remove();
    }
  }
}

function blockRemoteContent(doc, allowImages) {
  let blocked = 0;
  if (allowImages) return 0;
  for (const image of Array.from(doc.querySelectorAll("img[src]"))) {
    const src = (image.getAttribute("src") || "").trim();
    if (!src || src.startsWith("data:") || src.startsWith("/api/inline")) continue;
    if (/^(https?:)?\/\//i.test(src)) {
      blocked += 1;
      image.setAttribute("src", TINY_GIF);
      image.setAttribute("data-blocked", "1");
      image.setAttribute("alt", image.getAttribute("alt") || "");
    }
  }
  return blocked;
}

function applyLinkPolicy(doc) {
  for (const anchor of doc.querySelectorAll("a[href]")) {
    const href = (anchor.getAttribute("href") || "").trim();
    if (!href) continue;
    if (/^(javascript|data|vbscript):/i.test(href)) {
      anchor.removeAttribute("href");
      continue;
    }
    anchor.setAttribute("target", "_blank");
    anchor.setAttribute("rel", "noreferrer noopener");
  }
}

/* -------------------------------------------------------------------------- */
/* Email document and iframe measurements                                     */
/* -------------------------------------------------------------------------- */

export const EMAIL_THEMES = {
  fog: {
    name: "Fog",
    bg: "#ffffff",
    ink: "#24282c",
    muted: "#5d686f",
    line: "#e3eaee",
    border: "#d8e1e6",
    bar: "#f6f9fa",
    quote: "#d5e0e5",
    link: "#2e5f9e",
    scheme: "light",
  },
  linen: {
    name: "Linen",
    bg: "#fcf7eb",
    ink: "#322c24",
    muted: "#756b5d",
    line: "#e6dccb",
    border: "#d8c9b2",
    bar: "#f6edda",
    quote: "#d9cbb5",
    link: "#2e5f9e",
    scheme: "light",
  },
  sepia: {
    name: "Sepia",
    bg: "#f3e3c8",
    ink: "#3b2f22",
    muted: "#7a6548",
    line: "#e0cba6",
    border: "#cbb58e",
    bar: "#ecd7b4",
    quote: "#cdb78f",
    link: "#7a4f1f",
    scheme: "light",
  },
  graphite: {
    name: "Graphite",
    bg: "#222529",
    ink: "#e9e9e7",
    muted: "#a9adb0",
    line: "#3b3f44",
    border: "#3c4146",
    bar: "#2a2e32",
    quote: "#4a5056",
    link: "#9fc3ee",
    scheme: "dark",
  },
  midnight: {
    name: "Midnight",
    bg: "#141b24",
    ink: "#e4eaf2",
    muted: "#a2adba",
    line: "#2c3947",
    border: "#2e3d4c",
    bar: "#1b2632",
    quote: "#3d4e60",
    link: "#9fc3ee",
    scheme: "dark",
  },
};

function baseCss(theme) {
  return `
  html, body { margin:0; padding:0; }
  html { background:${theme.bg}; color-scheme:${theme.scheme}; }
  body {
    background:${theme.bg};
    color:${theme.ink};
    font: 15px/1.55 "Helvetica Neue", "Nimbus Sans", "Liberation Sans", Arial, sans-serif;
    overflow-x:hidden;
    overflow-wrap:break-word;
    -webkit-text-size-adjust:100%;
  }
  img { max-width:100% !important; height:auto !important; }
  table { max-width:100% !important; }
  pre { white-space:pre-wrap; overflow-wrap:break-word; }
  blockquote { margin: 0 0 0 12px; padding-left: 12px; border-left: 2px solid ${theme.quote}; color:${theme.muted}; }
  a { color:${theme.link}; text-decoration:underline; }
  h1,h2,h3,h4 { line-height:1.3; }
  .courier-plain { white-space:pre-wrap; }
`;
}

let colorProbe = null;

function cssColorChannels(value) {
  let text = String(value || "").trim().toLowerCase();
  if (!text) return null;
  text = text.replace(/\s*!important\s*$/, "").trim();
  if (
    !text ||
    text === "inherit" ||
    text === "currentcolor" ||
    text === "transparent"
  ) {
    return null;
  }
  if (text === "windowtext" || text === "auto") {
    return [0, 0, 0, 1];
  }
  try {
    if (!colorProbe && typeof document !== "undefined") {
      const canvas = document.createElement("canvas");
      canvas.width = 1;
      canvas.height = 1;
      colorProbe = canvas.getContext("2d");
    }
    if (colorProbe) {
      colorProbe.fillStyle = "#ffffff";
      colorProbe.fillStyle = text;
      const normalized = String(colorProbe.fillStyle || "");
      if (normalized.startsWith("#")) {
        const hex = normalized.slice(1);
        if (hex.length === 6) {
          return [
            parseInt(hex.slice(0, 2), 16),
            parseInt(hex.slice(2, 4), 16),
            parseInt(hex.slice(4, 6), 16),
            1,
          ];
        }
        if (hex.length === 3) {
          return [
            parseInt(hex[0] + hex[0], 16),
            parseInt(hex[1] + hex[1], 16),
            parseInt(hex[2] + hex[2], 16),
            1,
          ];
        }
      }
      const rgb = normalized.match(/^rgba?\(([^)]+)\)$/);
      if (rgb) {
        const parts = rgb[1]
          .split(/[,\s/]+/)
          .filter(Boolean)
          .map(Number);
        if (parts.length >= 3 && parts.slice(0, 3).every(Number.isFinite)) {
          return [
            parts[0],
            parts[1],
            parts[2],
            parts.length > 3 && Number.isFinite(parts[3]) ? parts[3] : 1,
          ];
        }
      }
    }
  } catch (error) {
    /* Treat unknown colours as safe. */
  }
  return null;
}

function isDarkCssColor(value) {
  const channels = cssColorChannels(value);
  if (!channels) return false;
  const [red, green, blue, alpha] = channels;
  if (alpha !== undefined && alpha < 0.15) return false;
  return Math.max(red, green, blue) / 255 < 0.6;
}

function hasExplicitBackground(element, root) {
  let node = element;
  while (node && node.nodeType === 1) {
    if (node.hasAttribute("bgcolor")) return true;
    const style = node.style;
    if (
      style &&
      (style.backgroundColor || style.backgroundImage || style.background)
    ) {
      return true;
    }
    if (node === root) break;
    node = node.parentElement;
  }
  return false;
}

function neutralizeDarkText(html) {
  const doc = makeDocument(html);
  for (const element of doc.body.querySelectorAll("[style]")) {
    const color = element.style.color;
    if (
      color &&
      isDarkCssColor(color) &&
      !hasExplicitBackground(element, doc.body)
    ) {
      element.style.removeProperty("color");
    }
  }
  for (const font of doc.body.querySelectorAll("font[color]")) {
    if (
      isDarkCssColor(font.getAttribute("color")) &&
      !hasExplicitBackground(font, doc.body)
    ) {
      font.removeAttribute("color");
    }
  }
  for (const style of doc.body.querySelectorAll("style")) {
    style.textContent = style.textContent.replace(
      /(^|[;{])(\s*)color\s*:\s*([^;}]+)(;?)/gi,
      (match, lead, _space, value) =>
        isDarkCssColor(value) ? lead : match
    );
  }
  return doc.body.innerHTML;
}

function emailDocument(fragment, allowImages, theme = EMAIL_THEMES.paper) {
  const remote = allowImages ? "https: http:" : "";
  const csp = [
    "default-src 'none'",
    `img-src data: http://127.0.0.1:* ${remote}`.trim(),
    "style-src 'unsafe-inline'",
    "font-src data:",
    "media-src data: http://127.0.0.1:*",
    "script-src 'none'",
    "object-src 'none'",
    "frame-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
  ].join("; ");
  return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<meta name="referrer" content="no-referrer">
<base target="_blank">
<style>${baseCss(theme)}</style></head>
<body>${fragment}</body></html>`;
}

function normalizeImageDimensions(doc) {
  for (const image of doc.querySelectorAll("img[height]")) {
    if (image.hasAttribute("width") || image.dataset.courierSizeFixed) {
      continue;
    }
    if (image.style.width || image.style.height) continue;
    const height = parseInt(image.getAttribute("height") || "0", 10);
    if (!height || height <= 2) continue;
    image.style.setProperty("height", `${height}px`, "important");
    image.style.setProperty("width", "auto", "important");
    image.dataset.courierSizeFixed = "1";
  }
}

function maxFixedWidth(doc) {
  let max = 0;
  for (const element of doc.querySelectorAll("table, div, td")) {
    const width = (element.getAttribute("width") || "").trim();
    if (width && !/%|auto/i.test(width)) {
      const value = parseInt(width, 10);
      if (value > max) max = value;
    }
    const style = element.getAttribute("style") || "";
    const match = style.match(
      /(?:^|;)\s*(?:min-)?width\s*:\s*(\d+)px/i
    );
    if (match) {
      const value = Number(match[1]);
      if (value > max) max = value;
    }
  }
  return max;
}

function applyEmailScale(doc, scale, designWidth) {
  const body = doc.body;
  if (body.dataset.courierScaled !== "1") {
    body.dataset.courierOrigWidth = body.style.width || "";
    body.dataset.courierOrigTransform = body.style.transform || "";
    body.dataset.courierOrigTransformOrigin =
      body.style.transformOrigin || "";
    body.dataset.courierOrigOverflowX = body.style.overflowX || "";
  }
  body.style.width = `${designWidth}px`;
  body.style.transform = `scale(${scale})`;
  body.style.transformOrigin = "top left";
  body.style.overflowX = "hidden";
  body.dataset.courierScaled = "1";
}

function clearEmailScale(doc) {
  const body = doc.body;
  if (body.dataset.courierScaled !== "1") return;
  if (body.dataset.courierOrigWidth) {
    body.style.width = body.dataset.courierOrigWidth;
  } else {
    body.style.removeProperty("width");
  }
  if (body.dataset.courierOrigTransform) {
    body.style.transform = body.dataset.courierOrigTransform;
  } else {
    body.style.removeProperty("transform");
  }
  if (body.dataset.courierOrigTransformOrigin) {
    body.style.transformOrigin = body.dataset.courierOrigTransformOrigin;
  } else {
    body.style.removeProperty("transform-origin");
  }
  if (body.dataset.courierOrigOverflowX) {
    body.style.overflowX = body.dataset.courierOrigOverflowX;
  } else {
    body.style.removeProperty("overflow-x");
  }
  delete body.dataset.courierScaled;
  delete body.dataset.courierOrigWidth;
  delete body.dataset.courierOrigTransform;
  delete body.dataset.courierOrigTransformOrigin;
  delete body.dataset.courierOrigOverflowX;
}

function fitWideEmail(doc) {
  try {
    normalizeImageDimensions(doc);
    const max = doc.documentElement.clientWidth || doc.body.clientWidth || 0;
    if (!max) return;
    const designWidth = maxFixedWidth(doc);
    const scale = designWidth > max + 1 ? max / designWidth : 1;
    if (scale < 0.999) {
      applyEmailScale(doc, scale, designWidth);
      scheduleFitMeasure(doc);
      return;
    }
    clearEmailScale(doc);
    for (const element of doc.querySelectorAll("[width]")) {
      if (element.tagName === "IMG") continue;
      const width = parseInt(element.getAttribute("width") || "0", 10);
      if (width > max) {
        element.setAttribute("width", "100%");
        element.style.setProperty("width", "100%", "important");
        element.style.setProperty("min-width", "0", "important");
        element.style.setProperty("max-width", "100%", "important");
      }
    }
    for (const element of doc.querySelectorAll("[style]")) {
      if (element.tagName === "IMG") continue;
      const style = element.getAttribute("style") || "";
      const widths = [
        ...style.matchAll(/(?:^|;)\s*(?:min-)?width\s*:\s*(\d+)px/gi),
      ].map((match) => Number(match[1]));
      if (widths.some((width) => width > max)) {
        element.style.setProperty("width", "100%", "important");
        element.style.setProperty("min-width", "0", "important");
        element.style.setProperty("max-width", "100%", "important");
      }
    }
    scheduleFitMeasure(doc);
  } catch (error) {
    /* Ignore layout probing failures. */
  }
}

function scheduleFitMeasure(doc) {
  try {
    const view = doc.defaultView;
    const frame = view ? view.frameElement : null;
    if (!view || !frame) return;
    view.requestAnimationFrame(() => measureFrame(frame));
  } catch (error) {
    /* Ignore detached frames. */
  }
}

function measureFrame(frame) {
  try {
    const doc = frame.contentDocument;
    if (!doc || !doc.body) return;
    const rect = doc.body.getBoundingClientRect();
    const height = Math.max(
      rect.bottom,
      doc.body.dataset.courierScaled === "1"
        ? rect.height
        : doc.body.scrollHeight,
      22
    );
    frame.style.height = `${Math.ceil(height) + 1}px`;
  } catch (error) {
    /* The frame may have been detached. */
  }
}

let resizeBound = false;
function ensureResizeHandler() {
  if (resizeBound) return;
  resizeBound = true;
  window.addEventListener("resize", () => {
    for (const frame of document.querySelectorAll("iframe.email-frame")) {
      fitWideEmail(frame.contentDocument);
      measureFrame(frame);
    }
  });
}



function collectImageUrls(html) {
  const urls = [];
  const doc = makeDocument(html || "");
  for (const image of doc.querySelectorAll("img[src]")) {
    const src = (image.getAttribute("src") || "").trim();
    if (!src || image.hasAttribute("data-blocked") || image.closest("a[href]")) {
      continue;
    }
    if (!urls.includes(src)) urls.push(src);
  }
  return urls;
}

function updateImageHotspots(wrap, frame, imageUrls, onImageClick) {
  const overlay = wrap.querySelector(".image-hotspots");
  if (!overlay || !onImageClick) return;
  overlay.innerHTML = "";
  const doc = frame.contentDocument;
  if (!doc || !doc.body) return;
  for (const image of doc.querySelectorAll("img[src]")) {
    if (image.hasAttribute("data-blocked") || image.closest("a[href]")) continue;
    const rect = image.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    const src = (image.getAttribute("src") || "").trim();
    if (!src) continue;
    const index = imageUrls.indexOf(src);
    const urls = index >= 0 ? imageUrls : [src];
    const hotspot = document.createElement("button");
    hotspot.type = "button";
    hotspot.className = "image-hotspot";
    hotspot.tabIndex = -1;
    hotspot.title = "Open image";
    hotspot.setAttribute("aria-label", "Open image");
    hotspot.style.left = `${Math.round(rect.left)}px`;
    hotspot.style.top = `${Math.round(rect.top)}px`;
    hotspot.style.width = `${Math.round(rect.width)}px`;
    hotspot.style.height = `${Math.round(rect.height)}px`;
    hotspot.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      onImageClick(urls, Math.max(0, index));
    });
    overlay.appendChild(hotspot);
  }
}

function appendFrame(container, frame, imageUrls, onImageClick) {
  const wrap = document.createElement("div");
  wrap.className = "email-frame-wrap";
  wrap.appendChild(frame);
  const overlay = document.createElement("div");
  overlay.className = "image-hotspots";
  wrap.appendChild(overlay);
  container.appendChild(wrap);
  const update = () =>
    updateImageHotspots(wrap, frame, imageUrls, onImageClick);
  const hookImages = () => {
    try {
      const doc = frame.contentDocument;
      if (!doc) return;
      for (const image of doc.querySelectorAll("img")) {
        if (image.dataset.hotspotHook) continue;
        image.dataset.hotspotHook = "1";
        image.addEventListener("load", update, { once: true });
        image.addEventListener("error", update, { once: true });
      }
    } catch (error) {
      /* Ignore detached frames. */
    }
  };
  const updateLater = () => {
    update();
    hookImages();
    window.setTimeout(update, 60);
    window.setTimeout(update, 350);
  };
  frame.addEventListener("load", updateLater);
  window.addEventListener("resize", update);
  update();
  return wrap;
}

function createFrame(
  fragment,
  allowImages,
  title,
  imageUrls = [],
  onImageClick = null,
  theme = EMAIL_THEMES.paper,
  onSettled = null,
  onEmailContext = null
) {
  ensureResizeHandler();
  const frame = document.createElement("iframe");
  frame.className = "email-frame";
  frame.title = title || "Email content";
  frame.setAttribute("sandbox", "allow-same-origin allow-popups allow-popups-to-escape-sandbox");
  frame.setAttribute("referrerpolicy", "no-referrer");
  frame.setAttribute("scrolling", "no");
  frame.addEventListener("load", () => {
    let settleTimer = null;
    let settled = false;
    let ready = false;
    let pendingImages = 0;
    const settle = () => {
      if (settled) return;
      settled = true;
      if (settleTimer) clearTimeout(settleTimer);
      window.setTimeout(() => {
        try {
          fitWideEmail(frame.contentDocument);
          measureFrame(frame);
        } catch (error) {
          /* The frame may be detached. */
        }
        if (onSettled) onSettled();
      }, 90);
    };
    const imageSettled = () => {
      try {
        fitWideEmail(frame.contentDocument);
        measureFrame(frame);
      } catch (error) {
        /* Ignore detached frames. */
      }
      pendingImages -= 1;
      if (pendingImages <= 0 && ready) settle();
    };
    try {
      const doc = frame.contentDocument;
      if (!doc) {
        settle();
        return;
      }
      fitWideEmail(doc);
      measureFrame(frame);
      doc.addEventListener("contextmenu", (event) => {
        const anchor = event.target.closest
          ? event.target.closest("a[href]")
          : null;
        const href = anchor ? (anchor.getAttribute("href") || "").trim() : "";
        if (onEmailContext && /^mailto:/i.test(href)) {
          let addressPart = href.replace(/^mailto:/i, "").split("?")[0];
          try {
            addressPart = decodeURIComponent(addressPart);
          } catch (error) {
            /* Keep the raw address. */
          }
          const addresses = addressPart
            .split(/[,;]+/)
            .map((value) => {
              const match = value.match(/<([^>]+)>/);
              return (match ? match[1] : value).trim();
            })
            .filter((value) => value.includes("@"));
          if (addresses.length) {
            event.preventDefault();
            event.stopPropagation();
            const rect = frame.getBoundingClientRect();
            onEmailContext(
              addresses,
              rect.left + event.clientX,
              rect.top + event.clientY
            );
            return;
          }
        }
        event.preventDefault();
      });
      for (const image of doc.querySelectorAll("img")) {
        image.loading = "eager";
        image.addEventListener(
          "load",
          () => {
            fitWideEmail(doc);
            measureFrame(frame);
          },
          { once: true }
        );
        image.addEventListener("error", () => measureFrame(frame), { once: true });
        if (!image.complete) {
          pendingImages += 1;
          image.addEventListener("load", imageSettled, { once: true });
          image.addEventListener("error", imageSettled, { once: true });
        }
        if (!image.closest("a[href]") && onImageClick) {
          image.style.cursor = "zoom-in";
        }
      }
      const openImage = (event) => {
        if (!onImageClick) return;
        const image = event.target.closest ? event.target.closest("img") : null;
        if (!image) return;
        if (image.closest("a[href]")) return;
        const src = (image.getAttribute("src") || "").trim();
        if (!src || image.hasAttribute("data-blocked")) return;
        const index = imageUrls.indexOf(src);
        event.preventDefault();
        event.stopPropagation();
        onImageClick(index >= 0 ? imageUrls : [src], Math.max(0, index));
      };
      doc.addEventListener("click", openImage);
      for (const image of doc.querySelectorAll("img")) {
        image.addEventListener("click", openImage);
      }
      window.setTimeout(() => {
        ready = true;
        if (pendingImages <= 0) settle();
      }, 380);
      settleTimer = window.setTimeout(settle, 1500);
    } catch (error) {
      /* Ignore cross-document issues. */
      settle();
    }
    window.setTimeout(() => {
      fitWideEmail(frame.contentDocument);
      measureFrame(frame);
    }, 60);
    window.setTimeout(() => {
      fitWideEmail(frame.contentDocument);
      measureFrame(frame);
    }, 350);
  });
  frame.srcdoc = emailDocument(fragment, allowImages, theme);
  return frame;
}

function createFold(options) {
  const wrap = document.createElement("div");
  wrap.className = `fold fold-${options.kind}`;
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "fold-toggle";
  toggle.setAttribute("aria-expanded", "false");
  const chevron = document.createElement("span");
  chevron.className = "fold-chevron";
  chevron.innerHTML = icon("chevronRight", 14);
  const label = document.createElement("span");
  label.textContent = options.label;
  toggle.append(chevron, label);
  const content = document.createElement("div");
  content.className = "fold-content";
  content.hidden = true;
  let built = false;

  const setOpen = (open) => {
    if (open) {
      if (!built) {
        built = true;
        options.render(content);
        window.setTimeout(() => {
          for (const frame of content.querySelectorAll("iframe.email-frame")) {
            measureFrame(frame);
          }
        }, 30);
      }
      content.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      label.textContent = options.openLabel || options.label;
      toggle.classList.add("open");
    } else {
      content.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      label.textContent = options.label;
      toggle.classList.remove("open");
    }
  };

  toggle.addEventListener("click", () => {
    setOpen(toggle.getAttribute("aria-expanded") !== "true");
  });
  wrap.append(toggle, content);
  if (options.startOpen) setOpen(true);
  return wrap;
}

function forwardedHeader(header = {}) {
  const head = document.createElement("button");
  head.type = "button";
  head.className = "forwarded-head";
  head.setAttribute("aria-expanded", "true");
  const line = document.createElement("div");
  line.className = "forwarded-head-line";
  const chevron = document.createElement("span");
  chevron.className = "forwarded-chevron";
  chevron.innerHTML = icon("chevronRight", 14);
  const from = document.createElement("span");
  from.className = "forwarded-from";
  from.textContent =
    header.fromName || header.fromEmail || "Earlier message";
  if (header.fromName && header.fromEmail) {
    from.title = `${header.fromName} <${header.fromEmail}>`;
  } else if (header.fromEmail) {
    from.title = header.fromEmail;
  }
  const date = document.createElement("span");
  date.className = "forwarded-date";
  date.textContent = header.date || "";
  line.append(chevron, from, date);
  head.appendChild(line);

  if (header.subject) {
    const subject = document.createElement("div");
    subject.className = "forwarded-subject";
    subject.textContent = header.subject;
    subject.title = header.subject;
    head.appendChild(subject);
  }
  if (header.to || header.cc) {
    const people = document.createElement("div");
    people.className = "forwarded-people";
    people.textContent = [
      header.to ? `To: ${header.to}` : "",
      header.cc ? `Cc: ${header.cc}` : "",
    ]
      .filter(Boolean)
      .join(" · ");
    people.title = people.textContent;
    head.appendChild(people);
  }
  return head;
}

function stripForwardedQuoteBorders(html) {
  const doc = makeDocument(html);
  for (const blockquote of doc.body.querySelectorAll("blockquote")) {
    blockquote.style.setProperty("border-left", "0", "important");
    blockquote.style.setProperty("padding-left", "0", "important");
    blockquote.style.setProperty("margin-left", "0", "important");
    blockquote.style.setProperty("color", "inherit", "important");
  }
  return doc.body.innerHTML;
}

function renderForwardedMessages(container, quoteHtml, options) {
  const messages = parseForwardedChain(quoteHtml);
  if (!messages.length) return;
  const order =
    options.forwardedOrder === "latest-last"
      ? "latest-last"
      : "latest-first";
  const ordered =
    order === "latest-last" ? [...messages].reverse() : messages;

  const thread = document.createElement("div");
  thread.className = "forwarded-thread";
  const toolbar = document.createElement("div");
  toolbar.className = "forwarded-toolbar";
  const orderWrap = document.createElement("label");
  orderWrap.className = "forwarded-order";
  const orderLabel = document.createElement("span");
  orderLabel.className = "forwarded-order-label";
  orderLabel.textContent = "Order";
  const orderSelect = document.createElement("select");
  orderSelect.className = "forwarded-order-select";
  orderSelect.setAttribute("aria-label", "Forwarded message order");
  orderSelect.innerHTML =
    '<option value="latest-first">Latest first</option>' +
    '<option value="latest-last">Latest last</option>';
  orderSelect.value = order;
  const list = document.createElement("div");
  list.className = "forwarded-list";
  orderSelect.addEventListener("change", () => {
    const next =
      orderSelect.value === "latest-last"
        ? "latest-last"
        : "latest-first";
    list.append(...Array.from(list.children).reverse());
    if (options.onForwardedOrderChange) {
      options.onForwardedOrderChange(next);
    }
  });
  orderWrap.append(orderLabel, orderSelect);
  toolbar.appendChild(orderWrap);
  if (ordered.length > 1) thread.appendChild(toolbar);
  thread.appendChild(list);

  for (const item of ordered) {
    const messageHtml = stripForwardedQuoteBorders(item.html);
    const analysis = analyzeEmail(messageHtml, {
      allowImages: options.allowImages,
      hideSignatures: options.hideSignatures,
      hideQuotes: true,
    });
    if (
      !analysis.main &&
      !analysis.signature &&
      !analysis.quote
    ) {
      continue;
    }
    const themeName = analysis.mainPlain ? options.selectedTheme : "fog";
    const theme = EMAIL_THEMES[themeName] || EMAIL_THEMES.fog;
    const message = document.createElement("div");
    message.className = "forwarded-message";
    applyPaperTheme(message, themeName);
    const head = forwardedHeader(item.header);
    head.addEventListener("click", () => {
      const collapsed = message.classList.toggle("collapsed");
      head.setAttribute("aria-expanded", collapsed ? "false" : "true");
    });
    if (options.onForwardedMessageContext) {
      head.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        event.stopPropagation();
        options.onForwardedMessageContext(
          {
            header: item.header,
            html: item.html,
            text: visibleText(makeDocument(item.html).body),
          },
          event.clientX,
          event.clientY
        );
      });
    }
    message.appendChild(head);

    const body = document.createElement("div");
    body.className = "message-body forwarded-body";
    applyPaperTheme(body, themeName);
    const frames = document.createElement("div");
    frames.className = "message-frames";
    body.appendChild(frames);

    const imageUrls = collectImageUrls(
      [analysis.main, analysis.signature].filter(Boolean).join("")
    );
    const mainHtml =
      theme.scheme === "dark"
        ? neutralizeDarkText(analysis.main)
        : analysis.main;
    appendFrame(
      frames,
      createFrame(
        mainHtml,
        options.allowImages,
        "Forwarded message",
        imageUrls,
        options.onImageClick || null,
        theme,
        null,
        options.onEmailContext || null
      ),
      imageUrls,
      options.onImageClick || null
    );

    if (analysis.signature) {
      body.appendChild(
        createFold({
          kind: "signature",
          label: "Show signature",
          openLabel: "Hide signature",
          render: (content) => {
            const sigThemeName = isPlainFragment(analysis.signature)
              ? themeName
              : "fog";
            const sigTheme =
              EMAIL_THEMES[sigThemeName] || EMAIL_THEMES.fog;
            const sigHtml =
              sigTheme.scheme === "dark"
                ? neutralizeDarkText(analysis.signature)
                : analysis.signature;
            const sigImages = collectImageUrls(analysis.signature);
            appendFrame(
              content,
              createFrame(
                sigHtml,
                options.allowImages,
                "Signature",
                sigImages,
                options.onImageClick || null,
                sigTheme,
                null,
                options.onEmailContext || null
              ),
              sigImages,
              options.onImageClick || null
            );
          },
        })
      );
    }

    if (analysis.quote) {
      body.appendChild(
        createFold({
          kind: "quote",
          label: "Show quoted text",
          openLabel: "Hide quoted text",
          render: (content) => {
            const quoteThemeName = isPlainFragment(analysis.quote)
              ? themeName
              : "fog";
            const quoteTheme =
              EMAIL_THEMES[quoteThemeName] || EMAIL_THEMES.fog;
            const quoteHtmlValue =
              quoteTheme.scheme === "dark"
                ? neutralizeDarkText(analysis.quote)
                : analysis.quote;
            const quoteImages = collectImageUrls(analysis.quote);
            appendFrame(
              content,
              createFrame(
                quoteHtmlValue,
                options.allowImages,
                "Quoted text",
                quoteImages,
                null,
                quoteTheme,
                null,
                options.onEmailContext || null
              ),
              quoteImages,
              null
            );
          },
        })
      );
    }

    message.appendChild(body);
    list.appendChild(message);
  }

  if (list.children.length) container.appendChild(thread);
}

/* -------------------------------------------------------------------------- */
/* Public renderer                                                            */
/* -------------------------------------------------------------------------- */

function isPlainMessage(message) {
  const html = (message.body_html || "").trim();
  if (!html) return true;
  return !DESIGN_TAGS.test(html);
}

function isPlainFragment(html) {
  return !DESIGN_TAGS.test(String(html || ""));
}

function applyPaperTheme(node, themeName) {
  const palette = EMAIL_THEMES[themeName] || EMAIL_THEMES.fog;
  node.dataset.emailTheme = themeName;
  node.style.setProperty("--paper-bg", palette.bg);
  node.style.setProperty("--paper-border", palette.border);
  node.style.setProperty("--paper-bar", palette.bar);
  node.style.setProperty("--paper-muted", palette.muted);
  node.style.setProperty("--paper-line", palette.line);
  node.style.setProperty("--paper-ink", palette.ink);
  node.style.setProperty("--paper-accent", palette.link);
}

function analyzeEmail(sanitized, options = {}) {
  const withImages = options.allowImages === true;
  const hideSignatures = options.hideSignatures !== false;
  const hideQuotes = options.hideQuotes !== false;
  const doc = makeDocument(sanitized);
  const body = doc.body;
  applyLinkPolicy(doc);
  removeTrackingPixels(doc);
  const blocked = blockRemoteContent(doc, withImages);

  try {
    let quoteHtml = "";
    let quoteFound = false;
    const beforeQuote = body.innerHTML;
    const quote = findQuoteBoundary(body, { allowEmptyPrefix: true });
    if (quote) {
      const prefixed = prefixHasContent(body, quote, doc);
      const strong = findStrongSignature(body);
      let quoteEnd = null;
      if (strong) {
        const start = signaturePrefixStart(strong);
        if (isBefore(quote, start) && !quote.contains(start)) {
          quoteEnd = start;
        }
      }
      const extracted = extractUntil(doc, body, quote, quoteEnd);
      if (prefixed || isForwardQuote(extracted)) {
        quoteFound = true;
        quoteHtml = extracted;
      } else {
        body.innerHTML = beforeQuote;
      }
    }

    const quoteForward = quoteFound && isForwardQuote(quoteHtml);
    let signatureHtml = "";
    let signatureCandidate = "";
    let signatureFound = false;
    if (hideSignatures) {
      const before = body.innerHTML;
      const signature = findSignatureBoundary(body, {
        allowEmptyPrefix: quoteForward,
      });
      if (signature) {
        signatureFound = true;
        signatureCandidate = extractFrom(doc, body, signature);
        if (containsMeaningfulContent(body) || quoteForward) {
          signatureHtml = signatureCandidate;
        } else {
          body.innerHTML = before;
        }
      }
    }

    // Choose the content theme from the main message only. A designed
    // signature or folded quote must not force plain main text onto Fog paper.
    const mainPlain = isPlainFragment(body.innerHTML);
    let main = body.innerHTML;
    let quoteFold = "";
    if (quoteFound) {
      if (hideQuotes || quoteForward) {
        quoteFold = quoteHtml;
      } else {
        main += quoteHtml;
      }
    }
    return {
      main,
      mainPlain,
      signature: signatureHtml,
      signatureFound,
      signatureCandidate,
      signaturePlain: isPlainFragment(signatureHtml),
      quote: quoteFold,
      quoteFound,
      quoteHtml,
      quoteForward,
      quotePlain: isPlainFragment(quoteHtml),
      blocked,
    };
  } catch (error) {
    return {
      main: sanitized,
      mainPlain: isPlainFragment(sanitized),
      signature: "",
      signatureFound: false,
      signatureCandidate: "",
      signaturePlain: true,
      quote: "",
      quoteFound: false,
      quoteHtml: "",
      quoteForward: false,
      quotePlain: true,
      blocked,
    };
  }
}

export function inspectEmailForDebug(message, options = {}) {
  const selectedTheme = EMAIL_THEMES[options.contentTheme]
    ? options.contentTheme
    : "fog";
  const rawPlain = isPlainMessage(message);
  const result = {
    plain_text: rawPlain,
    raw_plain_text: rawPlain,
    selected_theme: selectedTheme,
    resolved_theme: rawPlain ? selectedTheme : "fog",
    has_body_html: Boolean(message.body_html && message.body_html.trim()),
    body_html_length: (message.body_html || "").length,
    body_text_length: (message.body_text || "").length,
    signature_detected: false,
    signature_preview: "",
    signature_theme: null,
    quote_detected: false,
    quote_forward: false,
    quote_preview: "",
    quote_theme: null,
    forwarded_messages: 0,
    forwarded_headers: [],
    design_tags: (
      (message.body_html || "").match(
        /<(img|table|style|link|video|svg|canvas|iframe|object|embed|picture|hr)\b/gi
      ) || []
    ).map((tag) => tag.toLowerCase()),
  };
  try {
    const rawHtml =
      (message.body_html && message.body_html.trim()) ||
      textToHtml(message.body_text || "");
    const doc = makeDocument(purify(rawHtml));
    const analysis = analyzeEmail(doc.body.innerHTML, {
      allowImages: false,
      hideSignatures: true,
      hideQuotes: true,
    });
    result.plain_text = analysis.mainPlain;
    result.resolved_theme = analysis.mainPlain ? selectedTheme : "fog";
    result.main_design_tags = (
      (analysis.main || "").match(
        /<(img|table|style|link|video|svg|canvas|iframe|object|embed|picture|hr)\b/gi
      ) || []
    ).map((tag) => tag.toLowerCase());
    result.signature_detected = analysis.signatureFound;
    if (analysis.signatureFound) {
      const holder = makeDocument(
        analysis.signatureCandidate || analysis.signature
      );
      result.signature_preview = visibleText(holder.body || holder)
        .trim()
        .slice(0, 1500);
      result.signature_theme = analysis.signaturePlain
        ? result.resolved_theme
        : "fog";
    }
    result.quote_detected = analysis.quoteFound;
    result.quote_forward = Boolean(analysis.quoteForward);
    if (analysis.quoteFound) {
      const holder = makeDocument(analysis.quoteHtml);
      result.quote_preview = visibleText(holder.body || holder)
        .trim()
        .slice(0, 1500);
      result.quote_theme = analysis.quotePlain
        ? result.resolved_theme
        : "fog";
    }
    if (analysis.quoteForward) {
      const forwarded = parseForwardedChain(analysis.quoteHtml);
      result.forwarded_messages = forwarded.length;
      result.forwarded_headers = forwarded.slice(0, 12).map((item) => ({
        from:
          item.header.fromName ||
          item.header.fromEmail ||
          "",
        date: item.header.date || "",
        subject: item.header.subject || "",
      }));
    }
  } catch (error) {
    result.error = String(error);
  }
  return result;
}

export function renderEmailBody(container, message, options = {}) {
  const token = options.token || "";
  const hideSignatures = options.hideSignatures !== false;
  const hideQuotes = options.hideQuotes !== false;
  const blockImagesPref = options.blockImages !== false;
  const selectedTheme = EMAIL_THEMES[options.contentTheme]
    ? options.contentTheme
    : "fog";
  const allowImagesForMessage = IMAGE_ALLOWANCES.has(`${message.account_id}:${message.id}`);
  let allowImages = allowImagesForMessage || !blockImagesPref;

  const rawHtml =
    (message.body_html && message.body_html.trim()) ||
    textToHtml(message.body_text || "");

  const preDoc = makeDocument(rawHtml);
  rewriteInlineImages(preDoc, message, token);
  const sanitized = purify(preDoc.body.innerHTML);

  container.innerHTML = "";
  const bodyShell = document.createElement("div");
  bodyShell.className = "message-body";
  container.appendChild(bodyShell);

  let mainSettled = false;
  const settleMain = () => {
    if (mainSettled) return;
    mainSettled = true;
    if (options.onSettled) options.onSettled();
  };

  function build() {
    bodyShell.innerHTML = "";
    const result = analyzeEmail(sanitized, {
      allowImages,
      hideSignatures,
      hideQuotes,
    });
    const mainTheme = result.mainPlain ? selectedTheme : "fog";
    applyPaperTheme(container, mainTheme);
    applyPaperTheme(bodyShell, mainTheme);
    const mainHtml =
      EMAIL_THEMES[mainTheme].scheme === "dark"
        ? neutralizeDarkText(result.main)
        : result.main;
    const mainHasContent = containsMeaningfulContent(
      makeDocument(result.main).body
    );
    const imageUrls = collectImageUrls(
      [result.main, result.signature].filter(Boolean).join("")
    );

    if (result.blocked > 0) {
      const bar = document.createElement("div");
      bar.className = "image-bar";
      const warning = document.createElement("span");
      warning.className = "image-bar-text";
      warning.innerHTML = `${icon("image", 15)}<span>${
        result.blocked === 1 ? "Image blocked" : `${result.blocked} images blocked`
      }</span>`;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "link-btn";
      button.textContent = "Show images";
      button.addEventListener("click", () => {
        allowImages = true;
        IMAGE_ALLOWANCES.add(`${message.account_id}:${message.id}`);
        build();
      });
      bar.append(warning, button);
      bodyShell.appendChild(bar);
    }

    const content = document.createElement("div");
    content.className = "message-frames";
    bodyShell.appendChild(content);

    if (!result.quoteForward || mainHasContent) {
      const main = createFrame(
        mainHtml,
        allowImages,
        "Message content",
        imageUrls,
        options.onImageClick || null,
        EMAIL_THEMES[mainTheme],
        settleMain,
        options.onEmailContext || null
      );
      appendFrame(content, main, imageUrls, options.onImageClick || null);
    } else {
      settleMain();
    }

    const folds = [];
    const signatureFold = result.signature
      ? {
          kind: "signature",
          label: "Show signature",
          openLabel: "Hide signature",
          html: result.signature,
        }
      : null;
    let quoteFold = null;
    if (result.quote) {
      if (result.quoteForward) {
        quoteFold = {
          kind: "forward",
          label: "Show forwarded messages",
          openLabel: "Hide forwarded messages",
          html: result.quote,
          startOpen: !hideQuotes,
        };
      } else {
        quoteFold = {
          kind: "quote",
          label: "Show quoted text",
          openLabel: "Hide quoted text",
          html: result.quote,
        };
      }
    }
    const forwardOnly = Boolean(result.quoteForward && !mainHasContent);
    if (forwardOnly && quoteFold) folds.push(quoteFold);
    if (signatureFold) folds.push(signatureFold);
    if (!forwardOnly && quoteFold) folds.push(quoteFold);

    for (const fold of folds) {
      content.appendChild(
        createFold({
          kind: fold.kind,
          label: fold.label,
          openLabel: fold.openLabel,
          startOpen: Boolean(fold.startOpen),
          render: (foldContent) => {
            if (fold.kind === "forward") {
              renderForwardedMessages(foldContent, fold.html, {
                allowImages,
                selectedTheme,
                hideSignatures,
                forwardedOrder: options.forwardedOrder,
                onForwardedOrderChange: options.onForwardedOrderChange,
                onForwardedMessageContext:
                  options.onForwardedMessageContext,
                onImageClick: options.onImageClick || null,
                onEmailContext: options.onEmailContext || null,
              });
              return;
            }
            const foldThemeName = isPlainFragment(fold.html)
              ? mainTheme
              : "fog";
            const foldTheme =
              EMAIL_THEMES[foldThemeName] || EMAIL_THEMES.fog;
            const foldHtml =
              foldTheme.scheme === "dark"
                ? neutralizeDarkText(fold.html)
                : fold.html;
            appendFrame(
              foldContent,
              createFrame(
                foldHtml,
                allowImages,
                fold.kind === "signature" ? "Signature" : "Quoted text",
                imageUrls,
                fold.kind === "quote"
                  ? null
                  : options.onImageClick || null,
                foldTheme,
                null,
                options.onEmailContext || null
              ),
              imageUrls,
              fold.kind === "quote"
                ? null
                : options.onImageClick || null
            );
          },
        })
      );
    }

    if (!mainHasContent && !result.quoteForward && !result.signature) {
      const empty = document.createElement("p");
      empty.className = "body-empty";
      empty.textContent = "This message has no readable content.";
      content.appendChild(empty);
    }
  }

  build();
}

export function sanitizeEmailHtml(html) {
  return purify(html || "");
}

export function clearImageAllowances() {
  IMAGE_ALLOWANCES.clear();
}
