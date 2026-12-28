import { useEffect, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { BarChart2, Check, Copy, Search, ShieldCheck } from "lucide-react";
import { EXAMPLE_ITEMS, LINKS, RESOURCE_ITEMS, TOOL_BANDS } from "../data.js";

const BAND_ICONS = {
  find: Search,
  analyze: BarChart2,
  verify: ShieldCheck,
};

const TABS = [
  {
    id: "tools",
    label: "Tools",
    helper: "What the AI can do for you automatically.",
  },
  {
    id: "examples",
    label: "Examples",
    helper: "Real starter questions you can paste into any chat.",
  },
  {
    id: "resources",
    label: "Resources",
    helper: "Read-only background reference info the AI can read.",
  },
];

const LINE_SPRING = { type: "spring", stiffness: 460, damping: 38 };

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

function ExampleCopyButton({ text }) {
  const [state, setState] = useState("idle");

  useEffect(() => {
    if (state === "idle") return;
    const timer = window.setTimeout(() => setState("idle"), 1600);
    return () => window.clearTimeout(timer);
  }, [state]);

  async function handleCopy() {
    const ok = await writeClipboard(text);
    setState(ok ? "copied" : "failed");
  }

  const copied = state === "copied";
  const label = copied ? "Copied" : state === "failed" ? "Failed" : "Copy";

  return (
    <button
      type="button"
      onClick={handleCopy}
      className={`ref-copy-btn${copied ? " is-copied" : ""}`}
      aria-label={copied ? "Copied example question" : "Copy example question"}
    >
      {copied ? (
        <Check size={12} strokeWidth={2.4} aria-hidden="true" />
      ) : (
        <Copy size={12} aria-hidden="true" />
      )}
      <span aria-live="polite">{label}</span>
    </button>
  );
}

function handleTabKeyDown(event, activeId, onSelect) {
  const idx = TABS.findIndex((t) => t.id === activeId);
  const next = {
    ArrowRight: (idx + 1) % TABS.length,
    ArrowLeft: (idx - 1 + TABS.length) % TABS.length,
    Home: 0,
    End: TABS.length - 1,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  const nextId = TABS[next].id;
  onSelect(nextId);
  event.currentTarget.querySelector(`#ref-tab-${nextId}`)?.focus();
}

export function ReferenceSection() {
  const [activeTab, setActiveTab] = useState("tools");
  const reduced = useReducedMotion();
  const currentTab = TABS.find((t) => t.id === activeTab) || TABS[0];

  const panelMotion = reduced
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
          transition: { duration: 0.13, ease: [0.4, 0, 1, 1] },
        },
      };

  return (
    <section id="reference" className="section ref-section">
      <div className="container">
        <div className="ref-head">
          <div className="section-header ref-heading">
            <h2>Reference</h2>
            <p>
              Everything built into the server, organized by what it helps you do
              with{" "}
              <a
                href={LINKS.dataGov}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-link"
              >
                data.gov.in
              </a>
              .
            </p>
          </div>

          <div
            className="ref-tabs"
            role="tablist"
            aria-label="MCP reference categories"
            onKeyDown={(e) => handleTabKeyDown(e, activeTab, setActiveTab)}
          >
            {TABS.map((tab) => {
              const active = tab.id === activeTab;
              return (
                <button
                  key={tab.id}
                  type="button"
                  role="tab"
                  id={`ref-tab-${tab.id}`}
                  aria-selected={active}
                  aria-controls={`ref-panel-${tab.id}`}
                  tabIndex={active ? 0 : -1}
                  className={`ref-tab-btn${active ? " is-active" : ""}`}
                  onClick={() => setActiveTab(tab.id)}
                >
                  <span>{tab.label}</span>
                  {active && (
                    <motion.span
                      className="ref-tab-line"
                      layoutId="reference-active-line"
                      transition={reduced ? { duration: 0 } : LINE_SPRING}
                      aria-hidden="true"
                    />
                  )}
                </button>
              );
            })}
          </div>
        </div>

        <p className="ref-helper" aria-live="polite">
          {currentTab.helper}
        </p>

        <div className="ref-content">
          <AnimatePresence mode="wait" initial={false}>
            {activeTab === "tools" && (
              <motion.div
                key="tools"
                id="ref-panel-tools"
                role="tabpanel"
                aria-labelledby="ref-tab-tools"
                className="ref-tool-columns"
                {...panelMotion}
              >
                {TOOL_BANDS.map((band) => {
                  const BandIcon = BAND_ICONS[band.id];
                  return (
                    <div key={band.id} className="ref-tool-col">
                      <div className="ref-col-head">
                        <span className="ref-col-title">
                          {BandIcon && (
                            <BandIcon size={14} strokeWidth={1.85} aria-hidden="true" />
                          )}
                          <span>{band.label}</span>
                        </span>
                      </div>
                      <ul className="ref-col-list">
                        {band.items.map((item) => (
                          <li key={item.name} className="ref-tool-item">
                            <strong>{item.title}</strong>
                            <p>{item.description}</p>
                            <code>{item.name}</code>
                          </li>
                        ))}
                      </ul>
                    </div>
                  );
                })}
              </motion.div>
            )}

            {activeTab === "examples" && (
              <motion.div
                key="examples"
                id="ref-panel-examples"
                role="tabpanel"
                aria-labelledby="ref-tab-examples"
                {...panelMotion}
              >
                <ul className="ref-examples-grid">
                  {EXAMPLE_ITEMS.map((item) => (
                    <li key={item.id} className="ref-example-card">
                      <div className="ref-example-top">
                        <span className="ref-example-tag">{item.category}</span>
                        <ExampleCopyButton text={item.example} />
                      </div>
                      <h3>{item.title}</h3>
                      <p className="ref-example-prompt">“{item.example}”</p>
                    </li>
                  ))}
                </ul>
                <p className="ref-examples-footnote">
                  Backed by the server&rsquo;s built-in prompt templates.
                </p>
              </motion.div>
            )}

            {activeTab === "resources" && (
              <motion.div
                key="resources"
                id="ref-panel-resources"
                role="tabpanel"
                aria-labelledby="ref-tab-resources"
                {...panelMotion}
              >
                <ul className="ref-resources-grid">
                  {RESOURCE_ITEMS.map((item) => (
                    <li key={item.name} className="ref-resource-card">
                      <div className="ref-resource-copy">
                        <strong>{item.title}</strong>
                        <p>{item.description}</p>
                      </div>
                      <code className="ref-resource-uri">{item.name}</code>
                    </li>
                  ))}
                </ul>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
      </div>
    </section>
  );
}
