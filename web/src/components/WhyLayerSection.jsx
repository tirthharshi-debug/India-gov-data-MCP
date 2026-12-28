import { useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import {
  Database,
  FileCheck2,
  Search,
  SlidersHorizontal,
} from "lucide-react";
import { WHY_LAYER_CARDS } from "../data.js";

const ICON_MAP = {
  fts5: Search,
  filters: SlidersHorizontal,
  duckdb: Database,
  citations: FileCheck2,
};

const MODES = [
  { id: "without", label: "Without layer" },
  { id: "with", label: "With layer" },
];

const PILL_SPRING = { type: "spring", stiffness: 400, damping: 32 };

export function WhyLayerGrid() {
  const [mode, setMode] = useState("with");
  const reduced = useReducedMotion();
  const isWith = mode === "with";

  function handleModeKeyDown(event) {
    const idx = MODES.findIndex((m) => m.id === mode);
    const next = {
      ArrowRight: (idx + 1) % MODES.length,
      ArrowLeft: (idx - 1 + MODES.length) % MODES.length,
      Home: 0,
      End: MODES.length - 1,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const nextMode = MODES[next].id;
    setMode(nextMode);
    event.currentTarget.querySelector(`#why-tab-${nextMode}`)?.focus();
  }

  const swapMotion = reduced
    ? {
        initial: { opacity: 0 },
        animate: { opacity: 1, transition: { duration: 0.12 } },
        exit: { opacity: 0, transition: { duration: 0.1 } },
      }
    : {
        initial: { opacity: 0, y: 5 },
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
    <div className="why-split">
      {/* Left editorial anchor column */}
      <div className="why-anchor">
        <h2>Why this layer exists</h2>
        <p>
          Calling{" "}
          <a
            href="https://data.gov.in"
            target="_blank"
            rel="noopener noreferrer"
            className="inline-link"
          >
            data.gov.in
          </a>{" "}
          directly breaks on IDs, spelling, raw table size, and missing
          citations.
        </p>

        <div
          className="why-toggle"
          role="tablist"
          aria-label="Compare querying data.gov.in with and without this MCP layer"
          onKeyDown={handleModeKeyDown}
        >
          {MODES.map((item) => {
            const active = mode === item.id;
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                id={`why-tab-${item.id}`}
                aria-selected={active}
                aria-controls="why-layer-grid"
                tabIndex={active ? 0 : -1}
                className={`why-toggle-btn${active ? " is-active" : ""}`}
                onClick={() => setMode(item.id)}
              >
                {active && (
                  <motion.span
                    className={`why-toggle-pill${
                      item.id === "without" ? " is-without" : " is-with"
                    }`}
                    layoutId="layer-mode-pill"
                    transition={reduced ? { duration: 0 } : PILL_SPRING}
                    aria-hidden="true"
                  />
                )}
                <span className="why-toggle-label">{item.label}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Right high-contrast editorial ledger */}
      <div
        id="why-layer-grid"
        role="tabpanel"
        aria-labelledby={`why-tab-${mode}`}
        className={`why-ledger${isWith ? " is-with" : " is-without"}`}
      >
        {WHY_LAYER_CARDS.map((card) => {
          const Icon = ICON_MAP[card.id];
          const copy = isWith ? card.withLayer : card.withoutLayer;

          return (
            <article
              key={card.id}
              className={`why-row${isWith ? " is-with" : " is-without"}`}
            >
              <div className="why-row-num" aria-hidden="true">
                {card.index}
              </div>

              <div className="why-row-body">
                <div className="why-row-kicker">
                  <Icon size={13} strokeWidth={1.85} aria-hidden="true" />
                  <span>{card.category}</span>
                </div>
                <AnimatePresence mode="wait" initial={false}>
                  <motion.div key={`${card.id}-${mode}`} {...swapMotion}>
                    <h3>{copy.title}</h3>
                    <p>{copy.description}</p>
                  </motion.div>
                </AnimatePresence>
              </div>

              <div className="why-row-meta">
                <span className="why-row-chip">
                  <span className="why-row-dot" aria-hidden="true" />
                  <span className="why-row-tag">{card.tag}</span>
                  <span className="why-row-sep" aria-hidden="true">/</span>
                  <code>{card.tool}</code>
                </span>
              </div>
            </article>
          );
        })}
      </div>
    </div>
  );
}
