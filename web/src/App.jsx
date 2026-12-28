import { ArrowUp } from "lucide-react";
import { LINKS } from "./data.js";

import { Hero, Navigation } from "./components/Hero.jsx";
import ParallaxMark from "./components/ParallaxMark.jsx";
import { ReferenceSection } from "./components/ReferenceSection.jsx";
import { SetupSection } from "./components/SetupSection.jsx";
import { WhyLayerGrid } from "./components/WhyLayerSection.jsx";
import { WorkflowPreview } from "./components/WorkflowPreview.jsx";

export default function App() {
  return (
    <>
      <Navigation />
      <main>
        <Hero />
        <WorkflowPreview />

        <section id="architecture" className="section">
          <div className="container">
            <WhyLayerGrid />
          </div>
        </section>

        <SetupSection />

        <ReferenceSection />
      </main>

      <footer className="footer">
        <div className="container">
          <div className="footer-top">
            <div className="footer-brand-block">
              <a href="#top" className="footer-brand">
                <ParallaxMark />
                <span>Parallax</span>
              </a>
              <p className="footer-summary">
                Released under the MIT License. Data belongs to respective ministries
                on data.gov.in.
              </p>
            </div>

            <div className="footer-col">
              <h3>Sources</h3>
              <ul>
                <li>
                  <a href={LINKS.github} target="_blank" rel="noopener noreferrer">
                    GitHub
                  </a>
                </li>
                <li>
                  <a href={LINKS.pypi} target="_blank" rel="noopener noreferrer">
                    PyPI
                  </a>
                </li>
                <li>
                  <a href={LINKS.dataGov} target="_blank" rel="noopener noreferrer">
                    data.gov.in
                  </a>
                </li>
              </ul>
            </div>
          </div>

          <div className="footer-bottom">
            <span>Open-source MCP server</span>
            <a href="#top" className="footer-top-btn" aria-label="Back to top" title="Back to top">
              <ArrowUp size={13} strokeWidth={2} aria-hidden="true" />
            </a>
          </div>
        </div>
      </footer>
    </>
  );
}
