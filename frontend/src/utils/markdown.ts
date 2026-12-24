/**
 * 轻量、无依赖的 Markdown 渲染器。
 *
 * 所有原始文本都会先做 HTML 转义，再只还原受支持的 Markdown 结构，
 * 因此模型输出里的原始 HTML 不会被执行；只有安全的图片和链接地址会被保留。
 */

export interface MarkdownRenderOptions {
  /** 在安全校验前改写图片地址，例如把工作区相对路径转换为预览接口地址 */
  resolveImageUrl?: (url: string) => string
  /** 在安全校验前改写链接地址 */
  resolveLinkUrl?: (url: string) => string
}

type ListLine = {
  indent: number
  ordered: boolean
  marker: string
  content: string
}

type ListNode = {
  content: string
  ordered: boolean
  start: number
  children: ListNode[]
}

const IMAGE_PATTERN =
  /!\[([^\]]*)\]\(\s*(?:<([^>\n]+)>|((?:[^()\s]|\([^()]*\))+))(?:\s+["']([^"'\n]*)["'])?\s*\)/g
const LINK_PATTERN =
  /\[([^\]]+)\]\(\s*(?:<([^>\n]+)>|((?:[^()\s]|\([^()]*\))+))(?:\s+["']([^"'\n]*)["'])?\s*\)/g

let inlineCallSequence = 0

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function escapeAttr(text: string): string {
  return escapeHtml(text)
}

function unescapeMarkdown(text: string): string {
  return text.replace(/\\([\\`*_{}\[\]()#+\-.!~|])/g, '$1')
}

/** 只允许 http(s)、mailto/tel、相对地址，以及图片的 data:image。 */
function sanitizeUrl(raw: string, image = false): string {
  const value = raw.trim()
  if (!value) return ''
  if (/[\u0000-\u0020\u007f]/.test(value)) return ''

  const probe = value.toLowerCase()
  if (probe.startsWith('//')) return value

  const protocol = /^([a-z][a-z0-9+.-]*):/.exec(probe)?.[1]
  if (!protocol) return value
  if (protocol === 'http' || protocol === 'https') return value
  if (!image && (protocol === 'mailto' || protocol === 'tel')) return value
  if (
    image &&
    protocol === 'data' &&
    /^data:image\/(?:png|jpe?g|gif|webp|bmp|avif|svg\+xml);base64,[a-z0-9+/=]+$/i.test(probe)
  ) {
    return value
  }
  return ''
}

function readAttribute(tag: string, name: string): string | undefined {
  const pattern = new RegExp(
    `\\b${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s"'=<>]+))`,
    'i',
  )
  const match = pattern.exec(tag)
  if (!match) return undefined
  return match[1] ?? match[2] ?? match[3] ?? ''
}

function renderImageHtml(
  alt: string,
  rawUrl: string,
  title: string | undefined,
  options: MarkdownRenderOptions,
): string {
  let url = rawUrl
  if (options.resolveImageUrl) {
    try {
      url = options.resolveImageUrl(rawUrl) || rawUrl
    } catch {
      url = rawUrl
    }
  }
  const safeUrl = sanitizeUrl(url, true)
  if (!safeUrl) return escapeHtml(alt || '图片')

  const altAttr = escapeAttr(alt || '')
  const titleAttr = title ? ` title="${escapeAttr(title)}"` : ''
  return `<img class="md-image" src="${escapeAttr(safeUrl)}" alt="${altAttr}"${titleAttr} loading="lazy" decoding="async" referrerpolicy="no-referrer" />`
}

function renderLinkHtml(
  label: string,
  rawUrl: string,
  title: string | undefined,
  options: MarkdownRenderOptions,
): string {
  let url = rawUrl
  if (options.resolveLinkUrl) {
    try {
      url = options.resolveLinkUrl(rawUrl) || rawUrl
    } catch {
      url = rawUrl
    }
  }
  const safeUrl = sanitizeUrl(url)
  if (!safeUrl) return renderInline(label, options)

  const titleAttr = title ? ` title="${escapeAttr(title)}"` : ''
  return `<a href="${escapeAttr(safeUrl)}" target="_blank" rel="noopener noreferrer"${titleAttr}>${renderInline(label, options)}</a>`
}

function renderInline(source: string, options: MarkdownRenderOptions): string {
  const callId = ++inlineCallSequence
  const tokens: string[] = []
  const prefix = `\u0001${callId}:\u0000`
  const stash = (html: string): string => {
    tokens.push(html)
    return `${prefix}${tokens.length - 1}\u0000`
  }

  let text = source.replace(/\r\n?/g, '\n')

  // 行内代码最先提取，避免其中出现的 Markdown 标记被继续解析。
  text = text.replace(/(`+)([\s\S]*?)\1/g, (_match, _ticks: string, code: string) => {
    let value = code
    if (/^ .* $/.test(value) && !/^\s+$/.test(value)) value = value.slice(1, -1)
    return stash(`<code>${escapeHtml(value)}</code>`)
  })

  // 兼容模型偶尔直接输出的 <img> 标签，只读取 src / alt / title 三个属性。
  text = text.replace(/<img\b[^>]*>/gi, (tag) => {
    const src = readAttribute(tag, 'src')
    if (!src) return stash(escapeHtml(tag))
    const alt = readAttribute(tag, 'alt') ?? ''
    const title = readAttribute(tag, 'title')
    return stash(renderImageHtml(alt, src, title, options))
  })

  text = text.replace(IMAGE_PATTERN, (_match, alt: string, angleUrl?: string, plainUrl?: string, title?: string) => {
    const rawUrl = angleUrl ?? plainUrl ?? ''
    if (!rawUrl) return stash(escapeHtml(unescapeMarkdown(alt) || '图片'))
    return stash(
      renderImageHtml(
        unescapeMarkdown(alt),
        rawUrl.trim(),
        title ? unescapeMarkdown(title) : undefined,
        options,
      ),
    )
  })

  text = text.replace(LINK_PATTERN, (_match, label: string, angleUrl?: string, plainUrl?: string, title?: string) => {
    const rawUrl = angleUrl ?? plainUrl ?? ''
    if (!rawUrl) return stash(renderInline(label, options))
    return stash(
      renderLinkHtml(
        label,
        rawUrl.trim(),
        title ? unescapeMarkdown(title) : undefined,
        options,
      ),
    )
  })

  text = text.replace(/<(https?:\/\/[^\s<>]+)>/gi, (_match, url: string) =>
    stash(renderLinkHtml(url, url, undefined, options)),
  )

  let html = escapeHtml(text)

  html = html.replace(/\*\*\*([^*\n]+)\*\*\*/g, '<strong><em>$1</em></strong>')
  html = html.replace(/\*\*([\s\S]+?)\*\*/g, '<strong>$1</strong>')
  html = html.replace(/__([\s\S]+?)__/g, '<strong>$1</strong>')
  html = html.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
  html = html.replace(/~~([\s\S]+?)~~/g, '<del>$1</del>')
  html = html.replace(/\n/g, '<br />')

  const restore = new RegExp(`\\u0001${callId}:\\u0000(\\d+)\\u0000`, 'g')
  return html.replace(restore, (_match, index: string) => tokens[Number(index)] ?? '')
}

function matchListLine(line: string): ListLine | null {
  const match = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/.exec(line)
  if (!match) return null
  const marker = match[2]
  return {
    indent: match[1].replace(/\t/g, '  ').length,
    ordered: /\d/.test(marker),
    marker,
    content: match[3],
  }
}

function renderListNodes(nodes: ListNode[], options: MarkdownRenderOptions): string {
  const output: string[] = []
  let index = 0

  while (index < nodes.length) {
    const ordered = nodes[index].ordered
    const start = nodes[index].start
    const items: string[] = []

    while (index < nodes.length && nodes[index].ordered === ordered) {
      const node = nodes[index]
      const task = /^\[([ xX])\]\s+(.*)$/.exec(node.content)
      let content: string
      if (task) {
        const checked = task[1].toLowerCase() === 'x' ? ' checked' : ''
        content = `<input class="md-task" type="checkbox" disabled${checked} /> ${renderInline(task[2], options)}`
      } else {
        content = renderInline(node.content, options)
      }
      const children = node.children.length ? renderListNodes(node.children, options) : ''
      items.push(`<li>${content}${children}</li>`)
      index += 1
    }

    const startAttr = ordered && start !== 1 ? ` start="${start}"` : ''
    const tag = ordered ? 'ol' : 'ul'
    output.push(`<${tag}${startAttr}>${items.join('')}</${tag}>`)
  }

  return output.join('')
}

function parseListBlock(
  lines: string[],
  start: number,
  options: MarkdownRenderOptions,
): { html: string; next: number } {
  const first = matchListLine(lines[start])
  if (!first) return { html: '', next: start + 1 }

  const baseIndent = first.indent
  let rootOrdered: boolean | null = null
  const roots: ListNode[] = []
  const stack: Array<{ indent: number; node: ListNode }> = []
  let index = start

  while (index < lines.length) {
    const line = lines[index]
    const match = matchListLine(line)

    if (!match) {
      if (!line.trim()) {
        let lookahead = index + 1
        while (lookahead < lines.length && !lines[lookahead].trim()) lookahead += 1
        const nextMatch = lookahead < lines.length ? matchListLine(lines[lookahead]) : null
        if (
          nextMatch &&
          nextMatch.indent >= baseIndent &&
          (nextMatch.indent > baseIndent || nextMatch.ordered === rootOrdered)
        ) {
          index = lookahead
          continue
        }
      }
      // 缩进的续行并入当前列表项
      if (/^\s+\S/.test(line) && stack.length > 0) {
        const current = stack[stack.length - 1].node
        current.content += `\n${line.trim()}`
        index += 1
        continue
      }
      break
    }

    const indent = match.indent
    if (indent < baseIndent) break

    if (indent === baseIndent) {
      if (rootOrdered === null) rootOrdered = match.ordered
      else if (match.ordered !== rootOrdered) break
    }

    const node: ListNode = {
      content: match.content,
      ordered: match.ordered,
      start: match.ordered ? Number.parseInt(match.marker, 10) || 1 : 1,
      children: [],
    }

    while (stack.length > 0 && stack[stack.length - 1].indent >= indent) {
      stack.pop()
    }
    if (stack.length > 0) {
      stack[stack.length - 1].node.children.push(node)
    } else {
      roots.push(node)
    }
    stack.push({ indent, node })
    index += 1
  }

  return { html: renderListNodes(roots, options), next: index }
}

function splitTableRow(line: string): string[] {
  let value = line.trim()
  if (value.startsWith('|')) value = value.slice(1)
  if (value.endsWith('|') && !value.endsWith('\\|')) value = value.slice(0, -1)

  const cells: string[] = []
  let current = ''
  let escaped = false
  for (const char of value) {
    if (escaped) {
      current += char
      escaped = false
    } else if (char === '\\') {
      escaped = true
    } else if (char === '|') {
      cells.push(current.trim())
      current = ''
    } else {
      current += char
    }
  }
  if (escaped) current += '\\'
  cells.push(current.trim())
  return cells
}

function parseTableAlignments(line: string): string[] | null {
  const cells = splitTableRow(line)
  if (cells.length === 0) return null
  const alignments: string[] = []
  for (const cell of cells) {
    if (!/^:?-{3,}:?$/.test(cell)) return null
    if (cell.startsWith(':') && cell.endsWith(':')) alignments.push('center')
    else if (cell.startsWith(':')) alignments.push('left')
    else if (cell.endsWith(':')) alignments.push('right')
    else alignments.push('')
  }
  return alignments
}

function isTableStart(lines: string[], index: number): boolean {
  if (index + 1 >= lines.length) return false
  if (!lines[index].includes('|') && !lines[index + 1].includes('|')) return false
  return parseTableAlignments(lines[index + 1]) !== null
}

function isBlockStart(lines: string[], index: number): boolean {
  const line = lines[index]
  if (!line.trim()) return true
  if (/^\s*(```+|~~~+)/.test(line)) return true
  if (/^\s{0,3}#{1,6}\s+/.test(line)) return true
  if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) return true
  if (/^\s{0,3}>\s?/.test(line)) return true
  if (matchListLine(line)) return true
  if (isTableStart(lines, index)) return true
  return false
}

function renderBlocks(lines: string[], options: MarkdownRenderOptions): string {
  const output: string[] = []
  let index = 0

  while (index < lines.length) {
    const line = lines[index]
    if (!line.trim()) {
      index += 1
      continue
    }

    const fence = /^\s*(```+|~~~+)\s*([\w.+-]*)\s*$/.exec(line)
    if (fence) {
      const marker = fence[1][0]
      const fenceLength = fence[1].length
      const lang = fence[2].slice(0, 32)
      const codeLines: string[] = []
      index += 1
      const closePattern = new RegExp(`^\\s*${marker === '`' ? '`' : '~'}{${fenceLength},}\\s*$`)
      while (index < lines.length && !closePattern.test(lines[index])) {
        codeLines.push(lines[index])
        index += 1
      }
      if (index < lines.length) index += 1
      const langClass = lang ? ` class="language-${escapeAttr(lang)}"` : ''
      output.push(`<pre><code${langClass}>${escapeHtml(codeLines.join('\n'))}</code></pre>`)
      continue
    }

    const heading = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line)
    if (heading) {
      const level = heading[1].length
      output.push(`<h${level}>${renderInline(heading[2], options)}</h${level}>`)
      index += 1
      continue
    }

    if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      output.push('<hr />')
      index += 1
      continue
    }

    if (/^\s{0,3}>\s?/.test(line)) {
      const quoteLines: string[] = []
      while (index < lines.length && /^\s{0,3}>\s?/.test(lines[index])) {
        quoteLines.push(lines[index].replace(/^\s{0,3}>\s?/, ''))
        index += 1
      }
      output.push(`<blockquote>${renderBlocks(quoteLines, options)}</blockquote>`)
      continue
    }

    if (isTableStart(lines, index)) {
      const headers = splitTableRow(lines[index])
      const alignments = parseTableAlignments(lines[index + 1]) ?? []
      index += 2
      const rows: string[][] = []
      while (index < lines.length && lines[index].trim() && lines[index].includes('|')) {
        if (/^\s*(```+|~~~+)/.test(lines[index])) break
        rows.push(splitTableRow(lines[index]))
        index += 1
      }

      const alignAttr = (column: number): string =>
        alignments[column] ? ` style="text-align:${alignments[column]}"` : ''
      const headCells = headers
        .map((cell, column) => `<th${alignAttr(column)}>${renderInline(cell, options)}</th>`)
        .join('')
      const bodyRows = rows
        .map((row) => {
          const cells = headers.map(
            (_header, column) => `<td${alignAttr(column)}>${renderInline(row[column] ?? '', options)}</td>`,
          )
          return `<tr>${cells.join('')}</tr>`
        })
        .join('')
      output.push(
        `<div class="md-table-wrap"><table><thead><tr>${headCells}</tr></thead>${bodyRows ? `<tbody>${bodyRows}</tbody>` : ''}</table></div>`,
      )
      continue
    }

    if (matchListLine(line)) {
      const parsed = parseListBlock(lines, index, options)
      if (parsed.html) output.push(parsed.html)
      index = Math.max(parsed.next, index + 1)
      continue
    }

    const paragraphLines: string[] = []
    while (index < lines.length && !isBlockStart(lines, index)) {
      paragraphLines.push(lines[index])
      index += 1
    }
    if (paragraphLines.length > 0) {
      output.push(`<p>${renderInline(paragraphLines.join('\n'), options)}</p>`)
    } else {
      // 理论上不会走到这里，兜底避免死循环。
      index += 1
    }
  }

  return output.join('')
}

export function renderMarkdown(source: string, options: MarkdownRenderOptions = {}): string {
  if (!source) return ''
  const lines = source.replace(/\r\n?/g, '\n').split('\n')
  return renderBlocks(lines, options)
}
