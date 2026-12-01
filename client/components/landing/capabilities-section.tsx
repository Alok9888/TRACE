"use client";

import Link from "next/link";
import { ArrowDown, ArrowRight, Cpu, KeyRound, Layers, Terminal, Wrench } from "lucide-react";

import { Reveal, SpotlightCard } from "@/components/landing/scroll-reveal";

const CAPABILITY_CARDS = [
  {
    code: "01",
    icon: Terminal,
    title: "Native MCP Support",
    summary:
      "Standards-compliant Streamable HTTP JSON-RPC server scoped per workspace via SHA-256 Bearer keys. Plug straight into Cursor, Claude Desktop, VS Code, or Windsurf.",
    meta: "POST /api/mcp · BEARER AUTH",
  },
  {
    code: "02",
    icon: Layers,
    title: "Multi-Source Pipeline",
    summary:
      "GitHub repositories, PDFs, Jupyter notebooks, Terraform/Docker/CI configs, and EPUB technical books indexed into one unified 384-dim PgVector store.",
    meta: "5 FORMATS · EXACT CITATIONS",
  },
  {
    code: "03",
    icon: Cpu,
    title: "Lightweight & Fast",
    summary:
      "Compiled Go binary running bounded goroutine pools in ~25 MB RAM, 64-chunk batched Cloudflare embeddings, direct CTE PgVector SQL, and 60 fps streamed SSE.",
    meta: "GO · ~25 MB RSS · DIRECT CTE SQL",
  },
  {
    code: "04",
    icon: Wrench,
    title: "Built-in MCP Tools",
    summary:
      "Focused, tenant-isolated tools with strict JSON schemas so agents discover sources, run semantic search, and pull exact excerpts with citations.",
    tools: [
      "list_sources",
      "search_knowledge",
      "get_source_details",
      "get_source_excerpts",
    ],
  },
] as const;

type CapabilityCard = (typeof CAPABILITY_CARDS)[number];

function CapabilityCardTile({
  card,
  visible,
  delay,
  mobile = false,
}: {
  card: CapabilityCard;
  visible: boolean;
  delay: number;
  mobile?: boolean;
}) {
  const Icon = card.icon;
  return (
    <Reveal visible={visible} delay={delay}>
      <SpotlightCard
        className={`group flex h-full flex-col justify-between border border-border/80 bg-card/75 backdrop-blur-sm ${
          mobile ? "p-3.5" : "p-5"
        }`}
      >
        <div
          className={`flex min-w-0 items-center justify-between gap-2 font-mono text-[10px] text-muted-foreground uppercase ${
            mobile ? "tracking-[0.12em]" : "tracking-[0.16em]"
          }`}
        >
          <span className="inline-flex shrink-0 items-center gap-2">
            <Icon className="size-3.5 text-foreground/80" />
            <span>{card.code}</span>
          </span>
          {"meta" in card ? (
            <span className="min-w-0 truncate text-right opacity-75">{card.meta}</span>
          ) : (
            <span className="shrink-0 opacity-75">4 TOOLS</span>
          )}
        </div>

        <div className={mobile ? "my-1.5" : "my-3"}>
          <h3
            className={`font-heading font-semibold tracking-[0.06em] text-foreground uppercase ${
              mobile ? "text-[15px]" : "text-lg"
            }`}
          >
            {card.title}
          </h3>
          <p
            className={`mt-1 text-muted-foreground ${
              mobile ? "text-xs leading-snug" : "text-[13px] leading-relaxed"
            }`}
          >
            {card.summary}
          </p>
        </div>

        {"tools" in card ? (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {card.tools.map((toolName) => (
              <code
                key={toolName}
                className="rounded-[2px] border border-border/90 bg-background/80 px-2 py-0.5 font-mono text-[10px] text-foreground/90"
              >
                {toolName}
              </code>
            ))}
          </div>
        ) : (
          <div className="h-px w-full bg-border/50" />
        )}
      </SpotlightCard>
    </Reveal>
  );
}

export function CapabilitiesSection({
  visibleDesktop,
  visibleMobilePart1,
  visibleMobilePart2,
  onOpenMcpModal,
  onNextMobilePart,
  onNextSection,
}: {
  visibleDesktop: boolean;
  visibleMobilePart1: boolean;
  visibleMobilePart2: boolean;
  onOpenMcpModal: () => void;
  onNextMobilePart: () => void;
  onNextSection: () => void;
}) {
  return (
    <>
      {/* =====================================================================
          MOBILE SLIDE 02A — CAPABILITIES PART 1 (Cards 01–02, strict 100dvh)
         ===================================================================== */}
      <section
        id="capabilities-mobile-1"
        data-snap-slide="capabilities-m1"
        data-chapter-index="1"
        className="relative flex h-[100dvh] w-full shrink-0 snap-start snap-always flex-col overflow-hidden border-t border-border/60 pt-14 md:hidden"
      >
        <div className="pointer-events-none absolute inset-0 overflow-hidden select-none">
          <img
            data-parallax-bg
            data-parallax-shift="-30"
            data-parallax-base-scale="1.05"
            data-parallax-scale-factor="0.04"
            src="/images/orbital-horizon.jpg"
            alt=""
            aria-hidden="true"
            className="h-full w-full scale-105 object-cover object-center opacity-[0.14] will-change-transform dark:opacity-[0.22] [mask-image:radial-gradient(ellipse_80%_70%_at_55%_55%,black_20%,transparent_100%)]"
          />
          <div className="mission-grid absolute inset-0 opacity-45" />
        </div>

        <div className="relative z-10 mx-auto flex w-full max-w-6xl flex-1 flex-col justify-between gap-2.5 px-4 pt-3.5 pb-[calc(0.875rem+env(safe-area-inset-bottom))]">
          <Reveal visible={visibleMobilePart1} className="space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <p className="font-mono text-[10px] tracking-[0.2em] text-muted-foreground uppercase">
                01 // CAPABILITIES · 1/2
              </p>
              <Link
                href="/docs"
                className="group inline-flex shrink-0 items-center gap-1.5 rounded-[2px] border border-foreground/45 bg-background/80 px-2.5 py-1 font-mono text-[10px] font-medium tracking-[0.14em] text-foreground uppercase backdrop-blur-sm transition-all duration-200 hover:border-foreground hover:bg-foreground hover:text-background"
              >
                <span>MCP Docs</span>
                <ArrowRight className="size-3 transition-transform duration-200 group-hover:translate-x-0.5" />
              </Link>
            </div>
            <h2 className="font-heading text-[1.45rem] leading-[1.06] font-semibold tracking-[0.04em] uppercase">
              Built for agents &amp; engineers.
            </h2>
          </Reveal>

          <div className="flex flex-col gap-2.5">
            {CAPABILITY_CARDS.slice(0, 2).map((card, idx) => (
              <CapabilityCardTile
                key={card.code}
                card={card}
                visible={visibleMobilePart1}
                delay={60 + idx * 70}
                mobile
              />
            ))}
          </div>

          <Reveal
            visible={visibleMobilePart1}
            delay={210}
            className="flex items-center justify-between gap-2 border-t border-border/70 pt-2.5 font-mono text-[10px] tracking-[0.14em] text-muted-foreground uppercase"
          >
            <span>01–02 / 04 · MCP &amp; PIPELINE</span>
            <button
              type="button"
              onClick={onNextMobilePart}
              className="group inline-flex shrink-0 items-center gap-1.5 text-foreground/85 transition-colors hover:text-foreground"
            >
              <span>More (03–04)</span>
              <ArrowDown className="size-3 transition-transform duration-200 group-hover:translate-y-0.5" />
            </button>
          </Reveal>
        </div>
      </section>

      {/* =====================================================================
          MOBILE SLIDE 02B — CAPABILITIES PART 2 (Cards 03–04, strict 100dvh)
         ===================================================================== */}
      <section
        id="capabilities-mobile-2"
        data-snap-slide="capabilities-m2"
        data-chapter-index="1"
        className="relative flex h-[100dvh] w-full shrink-0 snap-start snap-always flex-col overflow-hidden border-t border-border/60 pt-14 md:hidden"
      >
        <div className="pointer-events-none absolute inset-0 overflow-hidden select-none">
          <img
            data-parallax-bg
            data-parallax-shift="-30"
            data-parallax-base-scale="1.05"
            data-parallax-scale-factor="0.04"
            src="/images/orbital-horizon.jpg"
            alt=""
            aria-hidden="true"
            className="h-full w-full scale-105 object-cover object-[65%_40%] opacity-[0.14] will-change-transform dark:opacity-[0.22] [mask-image:radial-gradient(ellipse_80%_70%_at_55%_55%,black_20%,transparent_100%)]"
          />
          <div className="mission-grid absolute inset-0 opacity-45" />
        </div>

        <div className="relative z-10 mx-auto flex w-full max-w-6xl flex-1 flex-col justify-between gap-2.5 px-4 pt-3.5 pb-[calc(0.875rem+env(safe-area-inset-bottom))]">
          <Reveal visible={visibleMobilePart2} className="space-y-1">
            <p className="font-mono text-[10px] tracking-[0.2em] text-muted-foreground uppercase">
              01 // CAPABILITIES · 2/2
            </p>
            <h2 className="font-heading text-[1.45rem] leading-[1.06] font-semibold tracking-[0.04em] uppercase">
              Speed &amp; agent tooling.
            </h2>
          </Reveal>

          <div className="flex flex-col gap-2.5">
            {CAPABILITY_CARDS.slice(2, 4).map((card, idx) => (
              <CapabilityCardTile
                key={card.code}
                card={card}
                visible={visibleMobilePart2}
                delay={60 + idx * 70}
                mobile
              />
            ))}
          </div>

          <Reveal
            visible={visibleMobilePart2}
            delay={210}
            className="flex items-center justify-between gap-2 border-t border-border/70 pt-2.5 font-mono text-[10px] tracking-[0.14em] text-muted-foreground uppercase"
          >
            <button
              type="button"
              onClick={onOpenMcpModal}
              className="inline-flex items-center gap-1.5 text-foreground/85 transition-colors hover:text-foreground"
            >
              <KeyRound className="size-3" />
              <span>Generate MCP Key</span>
            </button>

            <button
              type="button"
              onClick={onNextSection}
              className="group inline-flex shrink-0 items-center gap-1.5 text-foreground/85 transition-colors hover:text-foreground"
            >
              <span>Benchmarks</span>
              <ArrowDown className="size-3 transition-transform duration-200 group-hover:translate-y-0.5" />
            </button>
          </Reveal>
        </div>
      </section>

      {/* =====================================================================
          DESKTOP SECTION 02 — CAPABILITIES & MCP SHOWCASE (Unchanged 100dvh)
         ===================================================================== */}
      <section
        id="capabilities"
        data-snap-slide="capabilities"
        data-chapter-index="1"
        className="relative hidden h-[100dvh] w-full shrink-0 snap-start snap-always flex-col overflow-hidden border-t border-border/60 pt-14 md:flex"
      >
        <div className="pointer-events-none absolute inset-0 overflow-hidden select-none">
          <img
            data-parallax-bg
            data-parallax-shift="-36"
            data-parallax-base-scale="1.05"
            data-parallax-scale-factor="0.05"
            src="/images/orbital-horizon.jpg"
            alt=""
            aria-hidden="true"
            className="h-full w-full scale-105 object-cover object-center opacity-[0.14] will-change-transform dark:opacity-[0.22] [mask-image:radial-gradient(ellipse_80%_70%_at_55%_55%,black_20%,transparent_100%)]"
          />
          <div className="mission-grid absolute inset-0 opacity-45" />
        </div>

        <div className="relative z-10 mx-auto flex w-full max-w-6xl flex-1 flex-col justify-between gap-6 px-6 py-9">
          {/* Crisp section header */}
          <Reveal
            visible={visibleDesktop}
            className="flex flex-row items-end justify-between gap-3"
          >
            <div className="space-y-1.5">
              <p className="font-mono text-[10px] tracking-[0.22em] text-muted-foreground uppercase">
                01 // CAPABILITIES
              </p>
              <h2 className="font-heading text-4xl leading-[1.04] font-semibold tracking-[0.04em] uppercase lg:text-5xl">
                Built for agents &amp; engineers.
              </h2>
            </div>

            <Link
              href="/docs"
              className="group inline-flex w-fit items-center gap-2 rounded-[2px] border border-foreground/45 bg-background/80 px-3.5 py-2 font-mono text-[10px] font-medium tracking-[0.16em] text-foreground uppercase backdrop-blur-sm transition-all duration-200 hover:border-foreground hover:bg-foreground hover:text-background"
            >
              <span>Read MCP Setup Docs</span>
              <ArrowRight className="size-3 transition-transform duration-200 group-hover:translate-x-0.5" />
            </Link>
          </Reveal>

          {/* 2x2 high-signal capability showcase */}
          <div className="grid grid-cols-2 gap-5">
            {CAPABILITY_CARDS.map((card, idx) => (
              <CapabilityCardTile
                key={card.code}
                card={card}
                visible={visibleDesktop}
                delay={70 + idx * 65}
              />
            ))}
          </div>

          {/* Footer telemetry bar */}
          <Reveal
            visible={visibleDesktop}
            delay={300}
            className="flex flex-wrap items-center justify-between gap-3 border-t border-border/70 pt-3 font-mono text-[10px] tracking-[0.16em] text-muted-foreground uppercase"
          >
            <div className="flex items-center gap-4">
              <button
                type="button"
                onClick={onOpenMcpModal}
                className="inline-flex items-center gap-1.5 text-foreground/85 transition-colors hover:text-foreground"
              >
                <KeyRound className="size-3" />
                <span>Generate MCP Key</span>
              </button>
              <span className="opacity-40">·</span>
              <Link
                href="/docs"
                className="inline-flex items-center gap-1 text-muted-foreground transition-colors hover:text-foreground"
              >
                <span>Docs</span>
                <ArrowRight className="size-3" />
              </Link>
            </div>

            <button
              type="button"
              onClick={onNextSection}
              className="group inline-flex items-center gap-1.5 text-foreground/85 transition-colors hover:text-foreground"
            >
              <span>Benchmarks</span>
              <ArrowDown className="size-3 transition-transform duration-200 group-hover:translate-y-0.5" />
            </button>
          </Reveal>
        </div>
      </section>
    </>
  );
}
