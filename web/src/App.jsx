import { useEffect, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Check,
  Clock,
  Copy,
  Database,
  FileCheck2,
  Search,
  SlidersHorizontal,
} from "lucide-react";
import {
  ARCHITECTURE_CARDS,
  EXAMPLE_PROMPTS,
  LINKS,
  LOCAL_CONFIG_CODE,
  LOCAL_INSTALL_CODE,
  LOCAL_SYNC_CODE,
  PROMPTS,
  REMOTE_TABS,
  RESOURCES,
  TOOLS,
  VERSION,
} from "./data.js";

const ICON_MAP = {
  fts5: Search,
  filters: SlidersHorizontal,
  duckdb: Database,
  citations: FileCheck2,
};

function CopyButton({ text, label = "Copy", className = "code-copy-btn" }) {
  const [feedback, setFeedback] = useState("");
  const copied = feedback === "Copied";

  useEffect(() => {
    if (!feedback) return;
    const timer = window.setTimeout(() => setFeedback(""), 1800);
    return () => window.clearTimeout(timer);
  }, [feedback]);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.className = "copy-fallback";
      try {
        document.body.appendChild(textarea);
        textarea.select();
        if (!document.execCommand("copy")) {
          setFeedback("Copy failed");
          return;
        }
      } catch {
        setFeedback("Copy failed");
        return;
      } finally {
        textarea.remove();
      }
    }
    setFeedback("Copied");
  }

  return (
    <button
      type="button"
      onClick={handleCopy}
      className={`${className} ${copied ? "is-copied" : ""}`}
      aria-label={feedback || label}
    >
      {copied ? <Check size={14} /> : <Copy size={14} />}
      <span aria-live="polite">{feedback || label}</span>
    </button>
  );
}

function CodeBlock({ title, code }) {
  return (
    <div className="code-block">
      <div className="code-block-header">
        <span>{title}</span>
        <CopyButton text={code} />
      </div>
      <pre>
        <code>{code}</code>
      </pre>
    </div>
  );
}

function handleTabKey(event) {
  const tabs = Array.from(event.currentTarget.querySelectorAll('[role="tab"]'));
  const index = tabs.indexOf(event.target);
  const next = {
    ArrowRight: (index + 1) % tabs.length,
    ArrowLeft: (index + tabs.length - 1) % tabs.length,
    Home: 0,
    End: tabs.length - 1,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  tabs[next].focus();
  tabs[next].click();
}

export default function App() {
  const [setupMode, setSetupMode] = useState("remote");
  const [activeClient, setActiveClient] = useState("claude");
  const [healthState, setHealthState] = useState({ status: "idle", detail: "Not checked" });


  async function checkHealth() {
    setHealthState({ status: "checking", detail: "Checking /health..." });
    const started = performance.now();
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 100_000);
    try {
      const res = await fetch(LINKS.healthUrl, { signal: controller.signal });
      const data = res.ok ? await res.json() : null;
      const elapsed = Math.round(performance.now() - started);
      if (res.ok && data?.status === "ok") {
        setHealthState({ status: "ok", detail: `${res.status} OK (${elapsed} ms)` });
      } else {
        setHealthState({ status: "error", detail: res.ok ? "Unexpected health response" : `HTTP ${res.status}` });
      }
    } catch {
      const detail = controller.signal.aborted ? "Health check timed out" : "Waking or unreachable, retry";
      setHealthState({ status: "error", detail });
    } finally {
      window.clearTimeout(timeout);
    }
  }

  return (
    <>
      <header className="nav">
        <div className="container nav-inner">
          <a href="#" className="brand">
            <img src="/favicon.svg" alt="" className="brand-mark" />
            <span>india-gov-data-mcp</span>
          </a>
          <nav className="nav-links" aria-label="Primary">
            <a href="#access">Access</a>
            <a href="#architecture">Tools</a>
            <a href="#setup">Setup</a>
            <a href="#examples">Examples</a>
            <span className="version-pill">v{VERSION}</span>
          </nav>
        </div>
      </header>

      <main>
        <section className="hero">
          <div className="container hero-grid">
            <div>
              <div className="eyebrow">
                <span className="eyebrow-dot" aria-hidden="true" />
                <span>Open-source MCP server for data.gov.in</span>
              </div>
              <h1>Connect AI agents to India's open government data.</h1>
              <p className="hero-lead">
                Query public datasets from api.data.gov.in over remote HTTPS or local stdio.
                Discover resource IDs with SQLite FTS5, resolve exact API filter values, run
                deterministic DuckDB aggregations, and return citations with every answer.
              </p>
              <div className="hero-actions">
                <CopyButton
                  text={LINKS.mcpUrl}
                  label="Copy /mcp URL"
                  className="btn btn-primary"
                />
                <a
                  href={LINKS.github}
                  target="_blank"
                  rel="noreferrer"
                  className="btn btn-secondary"
                >
                  GitHub
                  <ArrowUpRight size={15} />
                </a>
                <a
                  href={LINKS.pypi}
                  target="_blank"
                  rel="noreferrer"
                  className="btn btn-secondary"
                >
                  PyPI v{VERSION}
                  <ArrowUpRight size={15} />
                </a>
              </div>
            </div>

            <aside className="endpoint-card" aria-label="Remote MCP endpoint details">
              <div className="endpoint-label">
                <span>Streamable HTTP endpoint</span>
                <span>Stateless MCP</span>
              </div>
              <div className="endpoint-url-row">
                <code>{LINKS.mcpUrl}</code>
                <CopyButton text={LINKS.mcpUrl} label="Copy" className="icon-copy" />
              </div>
              <div className="endpoint-meta">
                <div className="meta-item">
                  <span>API key env var</span>
                  <strong>DATA_GOV_API_KEY</strong>
                </div>
                <div className="meta-item">
                  <span>HTTPS headers</span>
                  <strong>Bearer / X-API-Key</strong>
                </div>
                <div className="meta-item">
                  <span>MCP capabilities</span>
                  <strong>{TOOLS.length} tools, {PROMPTS.length} prompts, {RESOURCES.length} resources</strong>
                </div>
                <div className="meta-item">
                  <span>Package version</span>
                  <strong>pypi v{VERSION}</strong>
                </div>
              </div>
            </aside>
          </div>
        </section>

        <section className="status-section" aria-label="Service status and cold-start notice">
          <div className="container">
            <div className="status-banner">
              <div className="status-text">
                <Clock size={18} />
                <p>
                  <strong>Free Render instance note:</strong> The hosted server sleeps after idle
                  periods and can take roughly 30 to 90 seconds to wake up. If a client handshake
                  times out on the first try, wait a moment and retry once.
                </p>
              </div>
              <div className="status-controls">
                <span
                  className={`status-pill ${healthState.status === "ok" ? "is-ok" : ""}`}
                >
                  <Activity size={13} />
                  {healthState.detail}
                </span>
                <button
                  type="button"
                  onClick={checkHealth}
                  disabled={healthState.status === "checking"}
                  className="status-btn"
                >
                  {healthState.status === "checking" ? "Waking..." : "Check /health"}
                </button>
              </div>
            </div>
          </div>
        </section>

        <section id="access" className="section">
          <div className="container">
            <div className="section-header">
              <h2>Hybrid BYOK and keyless access</h2>
              <p>
                Remote HTTPS accepts your own free data.gov.in API key per request, with no server
                storage. Keyless clients can still connect and search the built-in catalog.
              </p>
            </div>
            <div className="byok-grid">
              <div className="panel">
                <span className="panel-tag">No authentication</span>
                <h3>Keyless catalog search</h3>
                <p>
                  Useful for clients like ChatGPT's "No authentication" connector mode when you
                  want to discover datasets before running live queries.
                </p>
                <ul className="panel-list">
                  <li>
                    Search the built-in SQLite FTS5 seed catalog via <code>search_catalog</code>
                  </li>
                  <li>Inspect curated resources and built-in MCP prompt templates</li>
                  <li>No API key header required during connector setup</li>
                </ul>
              </div>
              <div className="panel">
                <span className="panel-tag accent">Bring your own key</span>
                <h3>Full live queries with DATA_GOV_API_KEY</h3>
                <p>
                  Register for a free personal key at{" "}
                  <a
                    href={LINKS.dataGov}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-link"
                  >
                    data.gov.in
                  </a>{" "}
                  to query live datasets, paginate past 100 rows, aggregate, and export.
                </p>
                <ul className="panel-list">
                  <li>
                    Remote HTTPS: pass <code>Authorization: Bearer &lt;key&gt;</code> or{" "}
                    <code>X-API-Key: &lt;key&gt;</code>
                  </li>
                  <li>
                    Local stdio: set <code>DATA_GOV_API_KEY</code> in your client config or{" "}
                    <code>.env</code>
                  </li>
                  <li>Key stays scoped to your request and is cleared afterward</li>
                </ul>
              </div>
            </div>
          </div>
        </section>

        <section id="architecture" className="section">
          <div className="container">
            <div className="section-header">
              <h2>Why this layer exists</h2>
              <p>
                Calling api.data.gov.in directly from an LLM fails on UUID discovery, strict
                filter spelling, raw JSON token cost, and missing provenance. Four focused layers
                handle that before rows reach the model.
              </p>
            </div>
            <div className="cards-4">
              {ARCHITECTURE_CARDS.map((card) => {
                const Icon = ICON_MAP[card.id];
                return (
                  <article key={card.id} className="feature-card">
                    <div className="feature-top">
                      <span className="feature-icon" aria-hidden="true">
                        <Icon size={17} />
                      </span>
                      <code className="tool-chip">{card.tool}</code>
                    </div>
                    <h3>{card.title}</h3>
                    <p>{card.description}</p>
                  </article>
                );
              })}
            </div>

            {Object.entries({ tools: TOOLS, prompts: PROMPTS, resources: RESOURCES }).map(([kind, items]) => (
              <div className="tool-strip" key={kind}>
                <div className="tool-strip-header">{items.length} MCP {kind}</div>
                <div className="tool-grid">
                  {items.map(({ name, summary }) => (
                    <div key={name} className="tool-row">
                      <code>{name}</code>
                      <span>{summary}</span>
                    </div>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </section>

        <section id="setup" className="section">
          <div className="container">
            <div className="section-header">
              <h2>Setup</h2>
              <p>
                Use the hosted Streamable HTTP endpoint for zero local setup, or run locally over
                stdio via pip.
              </p>
            </div>

            <div className="mode-switch" role="tablist" onKeyDown={handleTabKey} aria-label="Connection mode">
              <button
                type="button"
                role="tab"
                id="mode-remote"
                aria-controls="panel-remote"
                tabIndex={setupMode === "remote" ? 0 : -1}
                aria-selected={setupMode === "remote"}
                className={`mode-btn ${setupMode === "remote" ? "is-active" : ""}`}
                onClick={() => setSetupMode("remote")}
              >
                Remote HTTPS
              </button>
              <button
                type="button"
                role="tab"
                id="mode-local"
                aria-controls="panel-local"
                tabIndex={setupMode === "local" ? 0 : -1}
                aria-selected={setupMode === "local"}
                className={`mode-btn ${setupMode === "local" ? "is-active" : ""}`}
                onClick={() => setSetupMode("local")}
              >
                Local stdio (pip)
              </button>
            </div>

            <div className="setup-box" role="tabpanel" id="panel-remote"
                 aria-labelledby="mode-remote" hidden={setupMode !== "remote"}>
                <div className="client-tabs" role="tablist" onKeyDown={handleTabKey} aria-label="MCP client">
                  {REMOTE_TABS.map((tab) => (
                    <button
                      key={tab.id}
                      type="button"
                      role="tab"
                      id={`client-${tab.id}`}
                      aria-controls={`config-${tab.id}`}
                      tabIndex={activeClient === tab.id ? 0 : -1}
                      aria-selected={activeClient === tab.id}
                      className={`client-tab ${activeClient === tab.id ? "is-active" : ""}`}
                      onClick={() => setActiveClient(tab.id)}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>
                {REMOTE_TABS.map((tab) => (
                  <div key={tab.id} className="setup-body" role="tabpanel" tabIndex={0}
                       id={`config-${tab.id}`} aria-labelledby={`client-${tab.id}`}
                       hidden={activeClient !== tab.id}>
                    <p className="setup-hint">{tab.hint}</p>
                    <CodeBlock title={`${tab.label} config`} code={tab.code} />
                    <p className="setup-note">{tab.note}</p>
                  </div>
                ))}
            </div>
            <div className="setup-box" role="tabpanel" id="panel-local" tabIndex={0}
                 aria-labelledby="mode-local" hidden={setupMode !== "local"}>
                <div className="setup-body local-stack">
                  <div>
                    <p className="setup-hint">
                      Install from PyPI (requires Python 3.11 or newer):
                    </p>
                    <CodeBlock title="Install" code={LOCAL_INSTALL_CODE} />
                  </div>
                  <div>
                    <p className="setup-hint">
                      Add the stdio server entry to Claude Desktop, Cursor, or Antigravity:
                    </p>
                    <CodeBlock title="mcp.json" code={LOCAL_CONFIG_CODE} />
                  </div>
                  <div>
                    <p className="setup-hint">
                      Optional: pre-populate your local SQLite FTS5 index with 1,500+ datasets:
                    </p>
                    <CodeBlock title="Sync catalog" code={LOCAL_SYNC_CODE} />
                  </div>
                </div>
            </div>
          </div>
        </section>

        <section id="examples" className="section">
          <div className="container">
            <div className="section-header">
              <h2>Example prompts</h2>
              <p>
                Paste any prompt below into a connected client to see discovery, filtering,
                DuckDB aggregation, and citation output working together.
              </p>
            </div>
            <div className="prompts-grid">
              {EXAMPLE_PROMPTS.map((item) => (
                <article key={item.category} className="prompt-card">
                  <div>
                    <div className="prompt-top">
                      <span className="prompt-category">{item.category}</span>
                      <CopyButton text={item.prompt} label="Copy" className="icon-copy" />
                    </div>
                    <p className="prompt-text">{item.prompt}</p>
                  </div>
                  <div className="prompt-tools">
                    {item.tools.map((tool) => (
                      <code key={tool}>{tool}</code>
                    ))}
                  </div>
                </article>
              ))}
            </div>
          </div>
        </section>
      </main>

      <footer className="footer">
        <div className="container footer-inner">
          <div>
            Released under the{" "}
            <a href={LINKS.license} target="_blank" rel="noreferrer" className="inline-link">
              MIT License
            </a>
            . Data belongs to respective ministries on data.gov.in.
          </div>
          <div className="footer-links">
            <a href={LINKS.github} target="_blank" rel="noreferrer">
              GitHub
              <ArrowUpRight size={14} />
            </a>
            <a href={LINKS.pypi} target="_blank" rel="noreferrer">
              PyPI
              <ArrowUpRight size={14} />
            </a>
            <a href={LINKS.healthUrl} target="_blank" rel="noreferrer">
              /health
              <ArrowUpRight size={14} />
            </a>
          </div>
        </div>
      </footer>
    </>
  );
}
