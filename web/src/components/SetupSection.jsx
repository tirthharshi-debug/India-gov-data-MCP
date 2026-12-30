import { useEffect, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import claude from "@lobehub/icons-static-svg/icons/claude-color.svg";
import chatgpt from "@lobehub/icons-static-svg/icons/openai.svg";
import cursor from "@lobehub/icons-static-svg/icons/cursor.svg";
import antigravity from "@lobehub/icons-static-svg/icons/antigravity-color.svg";
import { Check, ChevronDown, Copy, KeyRound, Terminal } from "lucide-react";
import { LINKS, LOCAL_CONFIG_CODE, LOCAL_INSTALL_CODE } from "../data.js";

let wakePingSent = false;

const MODES = [
  { id: "hosted", label: "Hosted HTTPS" },
  { id: "stdio", label: "Local STDIO" },
];

const HOSTED_CLIENTS = [
  {
    id: "claude",
    label: "Claude",
    icon: claude,
    surface: "Web & Desktop",
    steps: [
      {
        label: "Open Connectors",
        text: "Go to claude.ai/customize/connectors and click + Add → Add custom connector.",
      },
      {
        label: "Paste the HTTPS URL",
        text: "Paste the endpoint URL above (port 443) and click Continue.",
      },
      {
        label: "Set auth & enable",
        text: "No sign-in is browse-only. For record queries, choose API key and enter your data.gov.in key:",
        code: "Send as: Authorization: Bearer",
      },
    ],
  },
  {
    id: "chatgpt",
    label: "ChatGPT",
    icon: chatgpt,
    monoIcon: true,
    surface: "Web (Plugins)",
    steps: [
      {
        label: "Open Plugins",
        text: "Go to chatgpt.com/plugins and click + → Add custom MCP server.",
      },
      {
        label: "Add URL & create plugin",
        text: "Paste the URL above, pick No authentication for browse-only access (record queries require a data.gov.in API key), accept the warning, and click Create as a plugin.",
      },
      {
        label: "Use in a chat",
        text: "Install the plugin, start a new chat, and type @ to select it.",
      },
    ],
  },
  {
    id: "cursor",
    label: "Cursor",
    icon: cursor,
    monoIcon: true,
    surface: "Desktop",
    steps: [
      {
        label: "Open MCP config",
        text: "Open Customize → MCPs, or edit ~/.cursor/mcp.json (.cursor/mcp.json per project).",
      },
      {
        label: "Add the remote URL",
        text: "Add a server entry with \"url\" set to the endpoint URL above.",
      },
      {
        label: "Optional key header",
        text: "Add \"headers\" for live queries (supports ${env:VAR}):",
        code: '"Authorization": "Bearer ${env:DATA_GOV_API_KEY}"',
      },
    ],
  },
  {
    id: "antigravity",
    label: "Antigravity",
    icon: antigravity,
    surface: "App / IDE / CLI",
    steps: [
      {
        label: "Open MCP Servers",
        text: "In App: Plugins → Installed → MCP Servers (+ Custom), or edit ~/.gemini/config/mcp_config.json.",
      },
      {
        label: "Add the server URL",
        text: "Set \"serverUrl\" to the URL above (IDE: … → Manage MCP Servers → View raw config).",
      },
      {
        label: "Optional header & reload",
        text: "Use + Add extra header or \"headers\" in JSON for live queries:",
        code: '"X-API-Key": "YOUR_KEY"',
      },
    ],
  },
];

const API_KEY_STEPS = [
  "Sign in or register on data.gov.in",
  "Open your account / API key section to generate a free key",
  "Paste it into your env / server config; keep it private",
];

const PILL_SPRING = { type: "spring", stiffness: 400, damping: 32 };

async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.className = "copy-fallback";
    try {
      document.body.appendChild(textarea);
      textarea.select();
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      textarea.remove();
    }
  }
}

function ActionCopyButton({ text, label = "Copy", className = "" }) {
  const [state, setState] = useState("idle");

  useEffect(() => {
    if (state === "idle") return;
    const timer = window.setTimeout(() => setState("idle"), 1800);
    return () => window.clearTimeout(timer);
  }, [state]);

  async function handleClick() {
    const ok = await writeClipboard(text);
    setState(ok ? "copied" : "failed");
  }

  const copied = state === "copied";
  const textLabel = copied ? "Copied" : state === "failed" ? "Failed" : label;

  return (
    <button
      type="button"
      onClick={handleClick}
      className={`${className}${copied ? " is-copied" : ""}`}
      aria-label={textLabel}
    >
      {copied ? <Check size={13} strokeWidth={2.4} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
      <span aria-live="polite">{textLabel}</span>
    </button>
  );
}

function handleRovingTabs(event, items, activeId, onSelect, idPrefix) {
  const idx = items.findIndex((item) => item.id === activeId);
  const next = {
    ArrowRight: (idx + 1) % items.length,
    ArrowLeft: (idx - 1 + items.length) % items.length,
    Home: 0,
    End: items.length - 1,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  const nextId = items[next].id;
  onSelect(nextId);
  event.currentTarget.querySelector(`#${idPrefix}-${nextId}`)?.focus();
}

export function SetupSection() {
  const [mode, setMode] = useState("hosted");
  const [activeClientId, setActiveClientId] = useState("claude");
  const [keyGuideOpen, setKeyGuideOpen] = useState(false);
  const reduced = useReducedMotion();

  useEffect(() => {
    if (wakePingSent) return;
    wakePingSent = true;
    try {
      fetch(LINKS.healthUrl, {
        method: "GET",
        mode: "no-cors",
        cache: "no-store",
      }).catch(() => {});
    } catch {
      // Silent fire-and-forget wake-up ping
    }
  }, []);

  const activeClient =
    HOSTED_CLIENTS.find((c) => c.id === activeClientId) || HOSTED_CLIENTS[0];

  const swapMotion = reduced
    ? {
        initial: { opacity: 0 },
        animate: { opacity: 1, transition: { duration: 0.12 } },
        exit: { opacity: 0, transition: { duration: 0.1 } },
      }
    : {
        initial: { opacity: 0, y: 6 },
        animate: {
          opacity: 1,
          y: 0,
          transition: { duration: 0.22, ease: [0.22, 1, 0.36, 1] },
        },
        exit: {
          opacity: 0,
          y: -4,
          transition: { duration: 0.12, ease: [0.4, 0, 1, 1] },
        },
      };

  return (
    <section id="setup" className="section setup-section">
      <div className="container">
        <div className="setup-layout">
          {/* Left rail: positioning + mode switch + primary copy target + API key guide */}
          <div className="setup-rail">
            <div className="setup-heading">
              <h2>Setup</h2>
              <p>
                Connect over the hosted HTTPS endpoint in seconds, or run the server
                locally via stdio.
              </p>
            </div>

            <div
              className="setup-mode-toggle"
              role="tablist"
              aria-label="Connection mode"
              onKeyDown={(e) =>
                handleRovingTabs(e, MODES, mode, setMode, "setup-mode")
              }
            >
              {MODES.map((item) => {
                const active = mode === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="tab"
                    id={`setup-mode-${item.id}`}
                    aria-selected={active}
                    aria-controls={`setup-panel-${item.id}`}
                    tabIndex={active ? 0 : -1}
                    className={`setup-mode-btn${active ? " is-active" : ""}`}
                    onClick={() => setMode(item.id)}
                  >
                    {active && (
                      <motion.span
                        className="setup-mode-pill"
                        layoutId="setup-mode-pill"
                        transition={reduced ? { duration: 0 } : PILL_SPRING}
                        aria-hidden="true"
                      />
                    )}
                    <span className="setup-mode-label">{item.label}</span>
                  </button>
                );
              })}
            </div>

            {mode === "hosted" ? (
              <div className="setup-primary-bar">
                <div className="setup-primary-top">
                  <span className="setup-primary-label">ENDPOINT</span>
                  <ActionCopyButton
                    text={LINKS.mcpUrl}
                    label="Copy URL"
                    className="setup-copy-primary"
                  />
                </div>
                <code className="setup-primary-code">{LINKS.mcpUrl}</code>
              </div>
            ) : (
              <div className="setup-primary-bar">
                <div className="setup-primary-top">
                  <span className="setup-primary-label is-icon">
                    <Terminal size={12} className="setup-install-icon" aria-hidden="true" />
                    INSTALL
                  </span>
                  <ActionCopyButton
                    text={LOCAL_INSTALL_CODE}
                    label="Copy"
                    className="setup-copy-primary"
                  />
                </div>
                <code className="setup-primary-code">{LOCAL_INSTALL_CODE}</code>
              </div>
            )}

            {/* Quiet collapsible free API key note */}
            <div className="api-key-block">
              <button
                type="button"
                className={`api-key-trigger${keyGuideOpen ? " is-open" : ""}`}
                aria-expanded={keyGuideOpen}
                aria-controls="api-key-steps"
                onClick={() => setKeyGuideOpen((open) => !open)}
              >
                <KeyRound size={14} aria-hidden="true" />
                <span>Free data.gov.in API key</span>
                <ChevronDown size={14} className="api-key-chevron" aria-hidden="true" />
              </button>

              <AnimatePresence initial={false}>
                {keyGuideOpen && (
                  <motion.div
                    id="api-key-steps"
                    className="api-key-drawer"
                    initial={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                    animate={
                      reduced
                        ? { opacity: 1 }
                        : { opacity: 1, height: "auto", transition: { duration: 0.22, ease: [0.22, 1, 0.36, 1] } }
                    }
                    exit={
                      reduced
                        ? { opacity: 0 }
                        : { opacity: 0, height: 0, transition: { duration: 0.16, ease: [0.4, 0, 1, 1] } }
                    }
                  >
                    <ol className="api-key-steps">
                      {API_KEY_STEPS.map((step, i) => (
                        <li key={step}>
                          <span className="api-key-num">{i + 1}</span>
                          <span>
                            {i === 0 ? (
                              <>
                                Sign in or register on{" "}
                                <a
                                  href={LINKS.dataGov}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="inline-link"
                                >
                                  data.gov.in
                                </a>
                              </>
                            ) : (
                              step
                            )}
                          </span>
                        </li>
                      ))}
                    </ol>
                  </motion.div>
                )}
              </AnimatePresence>
            </div>
          </div>

          {/* Right column: single-surface client switcher or JSON config */}
          <div className="setup-stage">
            <AnimatePresence mode="wait" initial={false}>
              {mode === "hosted" ? (
                <motion.div
                  key="hosted"
                  id="setup-panel-hosted"
                  role="tabpanel"
                  aria-labelledby="setup-mode-hosted"
                  className="setup-surface"
                  {...swapMotion}
                >
                  <div
                    className="setup-client-tabs"
                    role="tablist"
                    aria-label="Supported remote MCP clients"
                    onKeyDown={(e) =>
                      handleRovingTabs(
                        e,
                        HOSTED_CLIENTS,
                        activeClientId,
                        setActiveClientId,
                        "setup-client"
                      )
                    }
                  >
                    {HOSTED_CLIENTS.map((client) => {
                      const active = client.id === activeClientId;
                      return (
                        <button
                          key={client.id}
                          type="button"
                          role="tab"
                          id={`setup-client-${client.id}`}
                          aria-selected={active}
                          aria-controls="setup-client-panel"
                          tabIndex={active ? 0 : -1}
                          className={`setup-client-tab${active ? " is-active" : ""}`}
                          onClick={() => setActiveClientId(client.id)}
                        >
                          {active && (
                            <motion.span
                              className="setup-client-indicator"
                              layoutId="hosted-client-line"
                              transition={reduced ? { duration: 0 } : PILL_SPRING}
                              aria-hidden="true"
                            />
                          )}
                          <img
                            src={client.icon}
                            alt=""
                            width="16"
                            height="16"
                            className={client.monoIcon ? "is-mono-icon" : undefined}
                          />
                          <span>{client.label}</span>
                        </button>
                      );
                    })}
                  </div>

                  <div
                    id="setup-client-panel"
                    role="tabpanel"
                    aria-labelledby={`setup-client-${activeClient.id}`}
                    className="setup-client-body"
                  >
                    <AnimatePresence mode="wait" initial={false}>
                      <motion.div key={activeClient.id} {...swapMotion}>
                        <div className="setup-client-head">
                          <strong>{activeClient.label}</strong>
                          <span className="setup-client-surface">{activeClient.surface}</span>
                        </div>
                        <ol className="setup-steps">
                          {activeClient.steps.map((step, i) => (
                            <li key={step.label}>
                              <span className="setup-step-num">{i + 1}</span>
                              <div>
                                <span className="setup-step-title">{step.label}</span>
                                <p>{step.text}</p>
                                {step.code && (
                                  <code className="setup-step-code">{step.code}</code>
                                )}
                              </div>
                            </li>
                          ))}
                        </ol>
                      </motion.div>
                    </AnimatePresence>
                  </div>

                  <div className="setup-surface-foot">
                    Hosted on free-tier infrastructure; first request after idle may take a few seconds to wake.
                  </div>
                </motion.div>
              ) : (
                <motion.div
                  key="stdio"
                  id="setup-panel-stdio"
                  role="tabpanel"
                  aria-labelledby="setup-mode-stdio"
                  className="setup-json-wrap"
                  {...swapMotion}
                >
                  <div className="setup-json-panel">
                    <div className="setup-json-header">
                      <div className="setup-json-title">
                        <span>Universal IDE JSON</span>
                        <span className="setup-lang-tag">json</span>
                      </div>
                      <ActionCopyButton
                        text={LOCAL_CONFIG_CODE}
                        label="Copy JSON"
                        className="setup-json-copy-btn"
                      />
                    </div>
                    <pre>
                      <code>
                        <span className="tok-punc">{"{\n"}</span>
                        {"  "}
                        <span className="tok-key">"mcpServers"</span>
                        <span className="tok-punc">{": {\n"}</span>
                        {"    "}
                        <span className="tok-key">"india-gov-data-mcp"</span>
                        <span className="tok-punc">{": {\n"}</span>
                        {"      "}
                        <span className="tok-key">"command"</span>
                        <span className="tok-punc">: </span>
                        <span className="tok-str">"india-gov-data-mcp"</span>
                        <span className="tok-punc">{",\n"}</span>
                        {"      "}
                        <span className="tok-key">"env"</span>
                        <span className="tok-punc">{": {\n"}</span>
                        {"        "}
                        <span className="tok-key">"DATA_GOV_API_KEY"</span>
                        <span className="tok-punc">: </span>
                        <span className="tok-str">"YOUR_DATA_GOV_API_KEY"</span>
                        <span className="tok-punc">{"\n      }\n    }\n  }\n}"}</span>
                      </code>
                    </pre>
                  </div>
                  <p className="setup-stdio-note">
                    Requires Python 3.11+ and works with any MCP-capable IDE or desktop client.
                  </p>
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        </div>
      </div>
    </section>
  );
}
