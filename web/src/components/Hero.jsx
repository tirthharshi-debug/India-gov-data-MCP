import { useEffect, useState } from "react";
import { ArrowRight, ArrowUpRight, Github } from "lucide-react";
import { motion } from "motion/react";
import { LINKS } from "../data.js";
import ParallaxMark from "./ParallaxMark.jsx";
import HeroScene3D from "./HeroScene3D.jsx";

export function Navigation() {
  const [scrolled, setScrolled] = useState(false);

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 36);
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  return (
    <header className={`nav${scrolled ? " is-scrolled" : ""}`}>
      <div className="container nav-inner">
        <a href="#top" className="brand">
          <ParallaxMark />
          Parallax
        </a>
        <nav className="nav-links" aria-label="Primary">
          <a href="#setup">Setup</a>
          <a href="#reference">Tools</a>
        </nav>
        <div className="nav-actions">
          <motion.a
            className="github"
            href={LINKS.github}
            target="_blank"
            rel="noreferrer"
            whileHover={{ y: -1 }}
            whileTap={{ scale: 0.98 }}
            transition={{ type: "spring", stiffness: 500, damping: 32 }}
          >
            <Github size={14} aria-hidden="true" />
            <span>GitHub</span>
            <ArrowUpRight size={12} aria-hidden="true" />
          </motion.a>
        </div>
      </div>
    </header>
  );
}

export function Hero() {
  return (
    <section className="hero" id="top" aria-labelledby="hero-title">
      <div id="atlas" className="hero-backdrop">
        <HeroScene3D />
        <div className="hero-scrim" aria-hidden="true" />
      </div>

      <div className="container hero-overlay">
        <div className="hero-copy">
          <h1 id="hero-title">
            India’s public data,
            <br />
            brought into <em>focus.</em>
          </h1>
          <p className="hero-lead">
            Discover, query, and cite official data.gov.in datasets directly from your AI assistant.
          </p>
          <div className="hero-actions">
            <a href="#setup" className="btn hero-connect">
              Connect MCP to AI <ArrowRight size={15} aria-hidden="true" />
            </a>
          </div>
        </div>
      </div>
    </section>
  );
}
