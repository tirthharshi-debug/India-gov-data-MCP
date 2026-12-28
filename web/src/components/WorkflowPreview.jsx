import { Fragment, useEffect, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import {
  ArrowRight,
  ArrowUpRight,
  BarChart3,
  CheckCircle2,
  ChevronRight,
  FileCheck2,
  Table2,
  Terminal,
} from "lucide-react";
import { LINKS } from "../data.js";

const CYCLE_MS = 5600;

const STEPS = [
  { id: "prompt", index: "01", label: "Prompt", icon: Terminal },
  { id: "aggregate", index: "02", label: "Analysis", icon: BarChart3 },
  { id: "rows", index: "03", label: "Records", icon: Table2 },
  { id: "cite", index: "04", label: "Citation", icon: FileCheck2 },
];

// Illustrative district literacy & gender parity comparison (Census-style sample)
const BAR_DATA = [
  { district: "Kottayam", rate: 97.2, delta: "-1.9 pp" },
  { district: "Pathanamthitta", rate: 96.5, delta: "-2.1 pp" },
  { district: "Ernakulam", rate: 95.9, delta: "-2.8 pp" },
  { district: "Kozhikode", rate: 95.1, delta: "-3.9 pp" },
];

const SAMPLE_ROWS = [
  { district: "Kottayam", total: "97.2%", female: "96.5%", gap: "-1.9 pp", source: "Census 2011" },
  { district: "Pathanamthitta", total: "96.5%", female: "95.8%", gap: "-2.1 pp", source: "Census 2011" },
  { district: "Ernakulam", total: "95.9%", female: "94.6%", gap: "-2.8 pp", source: "Census 2011" },
];

// Deterministic stats derived strictly from BAR_DATA
const AVG_RATE = (
  BAR_DATA.reduce((sum, item) => sum + item.rate, 0) / BAR_DATA.length
).toFixed(1);
const TOP_ITEM = BAR_DATA[0];
const LOW_ITEM = BAR_DATA[BAR_DATA.length - 1];
const SPREAD_PP = (TOP_ITEM.rate - LOW_ITEM.rate).toFixed(1);

function handleStepKeyDown(event, activeIndex, onSelect) {
  const next = {
    ArrowRight: (activeIndex + 1) % STEPS.length,
    ArrowLeft: (activeIndex - 1 + STEPS.length) % STEPS.length,
    Home: 0,
    End: STEPS.length - 1,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  onSelect(next);
  event.currentTarget.querySelector(`#preview-tab-${STEPS[next].id}`)?.focus();
}

export function WorkflowPreview() {
  const reduced = useReducedMotion();
  const [activeIndex, setActiveIndex] = useState(0);
  const [isHovered, setIsHovered] = useState(false);
  const [isFocused, setIsFocused] = useState(false);

  const isCyclePaused = Boolean(reduced) || isHovered || isFocused;

  useEffect(() => {
    if (isCyclePaused) return;
    const timer = window.setInterval(() => {
      setActiveIndex((prev) => (prev + 1) % STEPS.length);
    }, CYCLE_MS);
    return () => window.clearInterval(timer);
  }, [isCyclePaused, activeIndex]);

  function handleCardClick(event) {
    if (event.target.closest("button, a, [role='tab']")) return;
    setActiveIndex((prev) => (prev + 1) % STEPS.length);
  }

  const currentStep = STEPS[activeIndex];
  const panelVariants = reduced
    ? { initial: { opacity: 0 }, animate: { opacity: 1 }, exit: { opacity: 0 } }
    : {
        initial: { opacity: 0, y: 10 },
        animate: {
          opacity: 1,
          y: 0,
          transition: { duration: 0.28, ease: [0.22, 1, 0.36, 1] },
        },
        exit: {
          opacity: 0,
          y: -6,
          transition: { duration: 0.16, ease: [0.4, 0, 1, 1] },
        },
      };

  return (
    <section
      id="workflow"
      className="showcase-section"
      aria-label="Interactive MCP query workflow preview"
    >
      <div className="container showcase-bridge">
        {/* Deliberate tonal matte stage framing the elevated product window */}
        <div
          className="showcase-matte"
          onPointerEnter={() => setIsHovered(true)}
          onPointerLeave={() => setIsHovered(false)}
          onFocusCapture={() => setIsFocused(true)}
          onBlurCapture={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget)) {
              setIsFocused(false);
            }
          }}
          onClick={handleCardClick}
        >
          {/* Matte stage top rail */}
          <div className="showcase-stage-rail">
            <div className="showcase-stage-title">
              <span className="showcase-live-dot" aria-hidden="true" />
              <span>Illustrative data.gov.in sample</span>
            </div>
            <span className="showcase-counter">
              {currentStep.index} / 0{STEPS.length}
            </span>
          </div>

          {/* Inner elevated showcase window */}
          <div className="preview-window">
            <div className="preview-head">
              <div
                className="preview-tabs"
                role="tablist"
                aria-label="Preview stages"
                onKeyDown={(e) => handleStepKeyDown(e, activeIndex, setActiveIndex)}
              >
                {STEPS.map((step, idx) => {
                  const Icon = step.icon;
                  const active = idx === activeIndex;
                  return (
                    <Fragment key={step.id}>
                      <button
                        type="button"
                        role="tab"
                        id={`preview-tab-${step.id}`}
                        aria-controls={`preview-panel-${step.id}`}
                        aria-selected={active}
                        tabIndex={active ? 0 : -1}
                        className={`preview-tab${active ? " is-active" : ""}`}
                        onClick={() => setActiveIndex(idx)}
                      >
                        {active && (
                          <motion.span
                            className="preview-tab-bg"
                            layoutId="preview-active-bg"
                            transition={
                              reduced
                                ? { duration: 0 }
                                : { type: "spring", stiffness: 420, damping: 36 }
                            }
                            aria-hidden="true"
                          />
                        )}
                        <span className="preview-tab-inner">
                          <Icon size={13} strokeWidth={1.85} aria-hidden="true" />
                          <span className="preview-tab-index">{step.index}</span>
                          <span className="preview-tab-label">{step.label}</span>
                        </span>
                      </button>
                      {idx < STEPS.length - 1 && (
                        <ChevronRight
                          size={12}
                          strokeWidth={1.8}
                          className="preview-tab-step-arrow"
                          aria-hidden="true"
                        />
                      )}
                    </Fragment>
                  );
                })}
              </div>

              <span className="preview-hint">Click to step forward</span>
            </div>

            <div className="preview-progress-track" aria-hidden="true">
              {!isCyclePaused && (
                <motion.div
                  key={`progress-${activeIndex}`}
                  className="preview-progress-bar"
                  initial={{ scaleX: 0 }}
                  animate={{ scaleX: 1 }}
                  transition={{ duration: CYCLE_MS / 1000, ease: "linear" }}
                />
              )}
            </div>

            <div className="preview-body">
              <AnimatePresence mode="wait">
                {currentStep.id === "prompt" && (
                  <motion.div
                    key="prompt"
                    id="preview-panel-prompt"
                    role="tabpanel"
                    aria-labelledby="preview-tab-prompt"
                    className="preview-panel preview-panel-prompt"
                    {...panelVariants}
                  >
                    <div className="preview-prompt-col">
                      <span className="preview-kicker">User prompt</span>
                      <p className="preview-quote">
                        “Compare district literacy rates and female-male parity gaps across
                        Kerala, rank the top districts, and cite the source.”
                      </p>
                      <div className="preview-flow-chain" aria-hidden="true">
                        <span>search_catalog</span>
                        <ArrowRight size={11} />
                        <span>query_records</span>
                        <ArrowRight size={11} />
                        <span>get_citation</span>
                      </div>
                    </div>

                    <div className="preview-code-slab">
                      <div className="preview-code-meta">
                        <span className="preview-code-method">tools/call</span>
                        <code>query_records</code>
                      </div>
                      <pre>
                        <code>
                          <span className="tok-punc">{"{\n"}</span>
                          {"  "}
                          <span className="tok-key">"query"</span>
                          <span className="tok-punc">: </span>
                          <span className="tok-str">"district literacy rate parity"</span>
                          <span className="tok-punc">{",\n"}</span>
                          {"  "}
                          <span className="tok-key">"filters"</span>
                          <span className="tok-punc">{": {\n"}</span>
                          {"    "}
                          <span className="tok-key">"state"</span>
                          <span className="tok-punc">: </span>
                          <span className="tok-str">"Kerala"</span>
                          <span className="tok-punc">{"\n  },\n"}</span>
                          {"  "}
                          <span className="tok-key">"sort"</span>
                          <span className="tok-punc">: </span>
                          <span className="tok-str">"literacy_rate desc"</span>
                          <span className="tok-punc">{"\n}"}</span>
                        </code>
                      </pre>
                    </div>
                  </motion.div>
                )}

                {currentStep.id === "aggregate" && (
                  <motion.div
                    key="aggregate"
                    id="preview-panel-aggregate"
                    role="tabpanel"
                    aria-labelledby="preview-tab-aggregate"
                    className="preview-panel preview-panel-analysis"
                    {...panelVariants}
                  >
                    <div className="preview-analysis-top">
                      <div>
                        <span className="preview-kicker">DuckDB aggregation</span>
                        <h3>Literacy rate &amp; gender parity gap</h3>
                      </div>
                      <div className="preview-kpi-strip">
                        <div className="preview-kpi">
                          <span className="preview-kpi-label">Avg literacy</span>
                          <strong>{AVG_RATE}%</strong>
                        </div>
                        <div className="preview-kpi">
                          <span className="preview-kpi-label">Top district</span>
                          <strong>{TOP_ITEM.rate.toFixed(1)}%</strong>
                        </div>
                        <div className="preview-kpi">
                          <span className="preview-kpi-label">Range spread</span>
                          <strong>{SPREAD_PP} pp</strong>
                        </div>
                      </div>
                    </div>

                    <div className="preview-analysis-grid">
                      <div className="preview-bar-list" role="list" aria-label="District literacy comparison">
                        {BAR_DATA.map((item, i) => (
                          <div key={item.district} className="preview-bar-row" role="listitem">
                            <span className="preview-bar-rank">0{i + 1}</span>
                            <span className="preview-bar-label">{item.district}</span>
                            <div className="preview-bar-track">
                              <motion.div
                                className={`preview-bar-fill${i === 0 ? " is-top" : ""}`}
                                initial={reduced ? { scaleX: item.rate / 100 } : { scaleX: 0 }}
                                animate={{ scaleX: item.rate / 100 }}
                                transition={
                                  reduced
                                    ? { duration: 0 }
                                    : { duration: 0.5, delay: i * 0.055, ease: [0.22, 1, 0.36, 1] }
                                }
                              />
                            </div>
                            <span className="preview-bar-value">{item.rate.toFixed(1)}%</span>
                            <span className="preview-bar-delta">{item.delta}</span>
                          </div>
                        ))}
                      </div>

                      <aside className="preview-summary-rail" aria-label="Distribution summary">
                        <span className="preview-summary-kicker">Top-to-fourth span</span>
                        <div className="preview-range-visual">
                          <div className="preview-range-end">
                            <strong>{TOP_ITEM.district}</strong>
                            <span>{TOP_ITEM.rate.toFixed(1)}%</span>
                          </div>
                          <div className="preview-range-line" aria-hidden="true">
                            <span className="preview-range-dot is-start" />
                            <span className="preview-range-bar" />
                            <span className="preview-range-dot is-end" />
                          </div>
                          <div className="preview-range-end">
                            <strong>{LOW_ITEM.district}</strong>
                            <span>{LOW_ITEM.rate.toFixed(1)}%</span>
                          </div>
                        </div>
                        <p className="preview-summary-note">
                          Computed in-memory with DuckDB from normalized Kerala district rows.
                        </p>
                      </aside>
                    </div>
                  </motion.div>
                )}

                {currentStep.id === "rows" && (
                  <motion.div
                    key="rows"
                    id="preview-panel-rows"
                    role="tabpanel"
                    aria-labelledby="preview-tab-rows"
                    className="preview-panel preview-panel-table"
                    {...panelVariants}
                  >
                    <div className="preview-table-head">
                      <div>
                        <span className="preview-kicker">Normalized records</span>
                        <h3>Structured table output</h3>
                      </div>
                      <span className="preview-meta-chip">snake_case · Kerala</span>
                    </div>
                    <div className="preview-table-wrap">
                      <table className="preview-table">
                        <thead>
                          <tr>
                            <th>District</th>
                            <th className="num">Literacy</th>
                            <th className="num">Female</th>
                            <th className="num">F−M Gap</th>
                            <th className="col-source">Dataset</th>
                          </tr>
                        </thead>
                        <tbody>
                          {SAMPLE_ROWS.map((row) => (
                            <tr key={row.district}>
                              <td className="district-cell">{row.district}</td>
                              <td className="num value-cell">{row.total}</td>
                              <td className="num">{row.female}</td>
                              <td className="num delta-cell">{row.gap}</td>
                              <td className="col-source">
                                <span className="preview-row-tag">{row.source}</span>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                    <div className="preview-table-foot">
                      <span>3 rows shown</span>
                      <span>filter: state=Kerala</span>
                    </div>
                  </motion.div>
                )}

                {currentStep.id === "cite" && (
                  <motion.div
                    key="cite"
                    id="preview-panel-cite"
                    role="tabpanel"
                    aria-labelledby="preview-tab-cite"
                    className="preview-panel preview-panel-cite"
                    {...panelVariants}
                  >
                    <div className="preview-cite-stack">
                      <div className="preview-cite-sheet">
                        <div className="preview-cite-top">
                          <div>
                            <span className="preview-kicker preview-kicker-verified">
                              <CheckCircle2 size={12} aria-hidden="true" />
                              Verified provenance
                            </span>
                            <h3>District-wise Literacy Rate &amp; Gender Parity (Census 2011)</h3>
                          </div>
                          <code className="preview-cite-badge">get_citation</code>
                        </div>

                        <dl className="preview-cite-grid">
                          <div>
                            <dt>Source body</dt>
                            <dd>Office of the Registrar General &amp; Census Commissioner</dd>
                          </div>
                          <div>
                            <dt>Resource reference</dt>
                            <dd>
                              <code>census-2011-district-literacy (sample)</code>
                            </dd>
                          </div>
                          <div>
                            <dt>Applied filter</dt>
                            <dd>state=Kerala · sort=literacy_rate desc</dd>
                          </div>
                          <div>
                            <dt>Portal</dt>
                            <dd>
                              <a
                                href={LINKS.dataGov}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-link preview-cite-link"
                              >
                                data.gov.in <ArrowUpRight size={13} aria-hidden="true" />
                              </a>
                            </dd>
                          </div>
                        </dl>
                      </div>
                    </div>
                  </motion.div>
                )}
              </AnimatePresence>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
