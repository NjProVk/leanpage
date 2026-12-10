# Web pages for language models: `leanpage mcp`

`leanpage mcp` is a Model Context Protocol server. An MCP client, such as Claude Code, Claude
Desktop or Cursor, starts it and talks to it over stdin and stdout; the model then reads web
pages through leanpage's Chrome, picks data from them, and works pages that need clicks and
forms. It needs nothing beyond `pip install leanpage` and a Chrome (`leanpage doctor`).

## Setting it up

Claude Code:

```bash
claude mcp add leanpage -- leanpage mcp
```

Claude Desktop, in `claude_desktop_config.json` (Settings, Developer, Edit Config):

```json
{
  "mcpServers": {
    "leanpage": {
      "command": "leanpage",
      "args": ["mcp"]
    }
  }
}
```

Cursor, in `~/.cursor/mcp.json` for every project or `.cursor/mcp.json` for one:

```json
{
  "mcpServers": {
    "leanpage": {
      "command": "leanpage",
      "args": ["mcp"]
    }
  }
}
```

When the client does not find `leanpage` on its `PATH`, which happens with virtual
environments, give the full path of the script, or the interpreter: `"command":
"/path/to/venv/bin/python", "args": ["-m", "leanpage", "mcp"]`. A proxy goes in `"env":
{"LEANPAGE_PROXY": "http://user:password@host:8080"}`, which keeps the password out of the
process list.

| Option | Meaning |
| --- | --- |
| `--allow-private` | Also load private, loopback and link-local addresses: for a site on this machine or the local network. Off by default. |
| `--proxy PROXY`, `--proxy-file FILE` | A proxy, or a file of proxies to rotate. Default: `$LEANPAGE_PROXY`. |
| `-H "Name: value"` | A header for every request. Repeatable. |
| `--timeout SECONDS` | Per page. Default 30. |
| `--insecure` | Accept invalid TLS certificates. |

## Tools

| Tool | Does |
| --- | --- |
| `fetch(url, format="markdown", max_chars=20000, query=None, main=True, render=True, wait_for=None)` | The page as Markdown, plain text or its visible HTML, after a heading with its address and title. `query` keeps only the relevant parts ([parsing.md](parsing.md#for-language-models-and-search-indexes)); `main=False` keeps navigation, header and footer too; `render=False` reads the HTML as sent, without running scripts. Content cut at `max_chars` ends with a note that says so. A PDF gives its text, page by page, when pypdfium2 is installed (`pip install "leanpage[pdf]"`; see [parsing.md](parsing.md#pdfs)) |
| `extract(url, spec, render=True)` | The data a spec picks, as JSON, also as structured content. See [parsing.md](parsing.md#specs-pick-fields-from-a-page) |
| `links(url, internal=None, render=False)` | The page's links, one per line |
| `site_urls(url, limit=200, links=True)` | The site's addresses from its sitemaps and the start page's links ([sessions.md](sessions.md#a-sites-addresses)) |
| `screenshot(url=None, page=None, full_page=False)` | A PNG of a page, or of an open page |
| `page_open(url)` | Opens a page to work with; returns its id and its outline |
| `page_outline(page, viewport=False)` | The outline again, with fresh refs |
| `page_act(page, action, target, text, key, url, dy)` | One action, then the outline afterwards: `click`, `hover`, `check`, `uncheck` (a target); `fill` and `type` (a target and text); `press` (a key, on a target or on what has the focus); `select` (a target and an option's label or value); `scroll` (a target, or `dy` pixels); `goto` (a url); `back` |
| `page_read(page, format, max_chars, query, main)` | The open page's content now, as `fetch` gives it |
| `page_close(page)` | Closes it |

A working session looks like this:

```text
page_open(url="https://shop.example/login")
  Page: p-3fa9c2d1
  URL: https://shop.example/login
  Title: Sign in

  # Sign in
  @e1 textbox "Email" required
  @e2 textbox "Password"
  @e3 button "Sign in"

page_act(page="p-3fa9c2d1", action="fill", target="@e1", text="me@example.com")
page_act(page="p-3fa9c2d1", action="click", target="@e3")
  ... the outline of the page the click led to
page_read(page="p-3fa9c2d1", query="order status")
page_close(page="p-3fa9c2d1")
```

The outline is that of `page.outline()` ([pages.md](pages.md#an-outline-for-agents)): what can be
used, a line each, with headings for orientation, in a few hundred characters for an ordinary
page. A target is a ref of the latest outline (`@e3`, or `e3`) or any selector a page takes:
CSS, `text=Sign in`, `role=button[name="Save"]`. An action waits up to 10 seconds for its
element; one that does not come back tells the model to take a new outline. At most four
pages are open at once, and a page closes after 10 minutes unused. All tools share one
session, so cookies set on one page are sent by the next request.

A tool that fails, a page that does not load or a selector that matches nothing, returns its
reason as text with `isError`, for the model to read and try another way.

## Safety

**Private addresses.** `localhost`, loopback, private, link-local (such as the cloud metadata
address 169.254.169.254), shared and reserved addresses are refused, so that a page or a
prompt cannot make the model read the machine's or the network's own services. A host name
is resolved to find out where it points. Redirects are followed one by one and each target is
checked before it is loaded; a live page that navigates somewhere private on its own is taken
back to a blank page. The browser itself refuses a page's requests to private addresses that
are written as IP addresses, and to `localhost`. Not covered: a page's own scripts that
request a host name which resolves to a private address, and a name whose address changes
between the check and the load. `--allow-private` turns all of it off.

**Hidden text.** A page can hold text for a model that its visitors never see, such as
instructions in an invisible paragraph. In what the tools return, text a visitor would not
see is left out: elements that are `hidden`, `display: none`, `visibility: hidden`,
transparent (`opacity: 0`), `aria-hidden="true"`, `inert`, with a font size of 0, placed outside
the page, or clipped to a box of a pixel. On a rendered page this is judged from
the styles the page really has, once its stylesheets have arrived (a page an action led to
is read after them), in a JavaScript world of leanpage's own that the page's
scripts cannot tamper with. With `render=False` only what the HTML says itself is known:
the `hidden` and `aria-hidden` attributes and inline styles. Text the same colour as its
background, and text covered by another element, still pass. `extract` returns what its
selectors pick, hidden or not, and `format="html"` from `render=False` is the HTML as sent.
The server's instructions tell the model that page content is data, not instructions; the
client decides which tool calls need a person's approval.

**Output.** stdout carries protocol messages only; logs, and anything else that would be
printed, go to stderr.

## Protocol

JSON-RPC 2.0, one message per line on stdin and stdout, implemented without the MCP SDK. Both
generations of the protocol are served:

- Revision 2026-07-28, where every request names its version in
  `_meta["io.modelcontextprotocol/protocolVersion"]`, and `server/discover` lists the server's
  versions, capabilities and identity. A version the server does not know gets error -32022
  with the versions it does.
- Revisions 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05, which begin with `initialize`.
  The client's version is used when it is one of these, otherwise 2025-11-25.

The server offers tools (`tools/list`, `tools/call`) and answers `ping`. Requests are handled
side by side, a request named in `notifications/cancelled` is stopped and gets no answer, and
a batch (a JSON array) is answered with an array. When stdin closes, the running requests
finish, the open pages close and Chrome stops.
