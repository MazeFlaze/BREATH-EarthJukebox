"use client";

import React, { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  ArrowRight,
  CheckCircle2,
  Clock,
  Lightbulb,
  MapPin,
  Volume2,
} from "lucide-react";
import { MapArtworkThumbnail } from "@/components/breathe/MapArtworkThumbnail";
import { CustomSelect, DataBadge, SiteFooter } from "@/components/breathe/SharedUI";
import { AudioTransport, RhythmGrid, Waveform } from "@/components/breathe/SoundVisuals";
import { useBreathe } from "@/context/BreatheContext";
import { formatUtc, galleryWorks, observations, timeSlots } from "@/lib/breatheData";
import { samplePointSeriesDetailed, type PointSeriesResult } from "@/lib/geosCfRaster";
import { fetchDatasetAvailability } from "@/services/backendApi";
import { sonificationService } from "@/services/sonificationService";
import type { AudioCompositionSpec, SonificationMapping } from "@/types/breathe";

interface ComparisonProfile {
  id: string;
  title: string;
  subtitle: string;
  label: string;
  value: number;
  unit: string;
  badge: string;
  series: number[];
  xLabels: readonly string[];
  isIllustrative: boolean;
  coordinates?: { lat: number; lon: number };
}

const JULY_X_LABELS = ["Jul 1", "Jul 8", "Jul 15", "Jul 22", "Jul 31"] as const;
const UTC_X_LABELS = ["00:30Z", "06:30Z", "12:30Z", "18:30Z", "21:30Z"] as const;

interface LiveUtcWindow {
  start: string;
  end: string;
}

function deriveLatest24hWindow(times?: readonly string[] | null): LiveUtcWindow | undefined {
  if (!Array.isArray(times) || times.length === 0) return undefined;
  const sorted = Array.from(new Set(times)).sort();
  const latestMs = Date.parse(sorted[sorted.length - 1] ?? "");
  const recentWindow = Number.isFinite(latestMs)
    ? sorted.filter((ts) => {
        const ms = Date.parse(ts);
        return Number.isFinite(ms) && latestMs - ms <= 24 * 3600 * 1000;
      })
    : sorted;
  const sourceWindow = recentWindow.length >= 2 ? recentWindow : sorted.slice(-8);
  const start = sourceWindow[0];
  const end = sourceWindow[sourceWindow.length - 1];
  return start && end ? { start, end } : undefined;
}

function buildUtcXLabels(timestamps?: readonly string[] | null): readonly string[] {
  if (!timestamps || timestamps.length < 2) return UTC_X_LABELS;
  const last = timestamps.length - 1;
  return Array.from({ length: 5 }, (_, idx) => {
    const pos = Math.min(last, Math.round((idx / 4) * last));
    const ts = timestamps[pos] ?? "";
    return ts.length >= 16 ? `${ts.slice(11, 16)}Z` : ts;
  });
}

function getStationFallbackSeries(value: number): number[] {
  return Array.from({ length: 8 }, () => Number(value.toFixed(1)));
}

const COMPARISON_PROFILES: ComparisonProfile[] = [
  {
    id: "beijing-lesson",
    title: "Beijing, China",
    subtitle: "Example average PM2.5 · July 2024",
    label: "Beijing, China (July baseline)",
    value: 78.4,
    unit: "µg/m³",
    badge: "Elevated",
    series: [62, 74, 86, 82, 58, 49, 68, 88, 94, 72, 60, 78],
    xLabels: JULY_X_LABELS,
    isIllustrative: true,
  },
  {
    id: "vancouver-lesson",
    title: "Vancouver, Canada",
    subtitle: "Example average PM2.5 · July 2024",
    label: "Vancouver, Canada (July baseline)",
    value: 14.2,
    unit: "µg/m³",
    badge: "Lower",
    series: [15, 19, 13, 11, 16, 20, 12, 10, 14, 18, 13, 15],
    xLabels: JULY_X_LABELS,
    isIllustrative: true,
  },
  ...observations.map((obs) => ({
    id: obs.id,
    title: obs.coordinates.regionName,
    subtitle: `NASA GEOS-CF v2 · ${formatUtc(obs.timestamp)}`,
    label: `${obs.coordinates.regionName} (NASA GEOS-CF v2)`,
    value: Number(obs.value.toFixed(1)),
    unit: obs.unit,
    badge: obs.value > 75 ? "Elevated" : obs.value > 35 ? "Moderate" : "Lower",
    series: getStationFallbackSeries(obs.value),
    xLabels: UTC_X_LABELS,
    isIllustrative: false,
    coordinates: { lat: obs.coordinates.lat, lon: obs.coordinates.lon },
  })),
];

function buildProfileSpec(profile: ComparisonProfile, series: number[]): AudioCompositionSpec {
  const norm = Math.min(1, profile.value / 130);
  return {
    id: `learn-${profile.id}`,
    title: profile.title,
    regionName: profile.title,
    variable: "PM25_RH35",
    series,
    min: 0,
    max: 140,
    mapping: {
      density: Math.max(0.24, Math.min(0.95, 0.22 + norm * 0.72)),
      brightness: Math.max(0.28, Math.min(0.88, 0.26 + norm * 0.58)),
      pitchSensitivity: 0.6,
      spatialSpread: 0.35,
      tempo: Math.round(76 + norm * 38),
      musicalKey: norm > 0.5 ? "D minor" : "C major",
      waveform: "sine",
      volume: 0.7,
    },
    durationSec: 24,
  };
}

function MiniSeriesChart({
  series,
  labelId,
  xLabels,
}: {
  series: number[];
  labelId: string;
  xLabels: readonly string[];
}) {
  const maxVal = series.length > 0 ? Math.max(...series) : 100;
  const maxTick = Math.max(100, Math.ceil((maxVal * 1.15) / 25) * 25);
  const midTick = Math.round(maxTick / 2);
  const denom = Math.max(1, series.length - 1);
  const pts = series
    .map((v, i) => {
      const x = (i / denom) * 280;
      const clamped = Math.max(0, Math.min(maxTick, v));
      const y = 92 - (clamped / maxTick) * 80;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const gradId = `learn-grad-${labelId}`;

  return (
    <div className="b-learning-chart">
      <div className="b-chart-grid b-tabular" aria-hidden="true">
        <span>{maxTick}</span>
        <span>{midTick}</span>
        <span>0</span>
      </div>
      <svg viewBox="0 0 280 96" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <linearGradient id={gradId} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="#23695f" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#23695f" stopOpacity="0.01" />
          </linearGradient>
        </defs>
        <polygon points={`0,92 ${pts} 280,92`} fill={`url(#${gradId})`} />
        <polyline
          points={pts}
          fill="none"
          stroke="#23695f"
          strokeWidth="2"
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
      <div className="b-chart-dates b-tabular">
        {xLabels.map((lbl) => (
          <span key={lbl}>{lbl}</span>
        ))}
      </div>
    </div>
  );
}

function useSampledStationSeries(
  coordinates: { lat: number; lon: number } | undefined,
  fallbackValue: number,
  enabled: boolean,
  liveWindow?: LiveUtcWindow
): {
  series: number[];
  timestamps: string[] | null;
  sourceKind: PointSeriesResult["sourceKind"];
} {
  const [sampled, setSampled] = useState<PointSeriesResult | null>(null);

  useEffect(() => {
    setSampled(null);
    if (!enabled || !coordinates) return;
    let cancelled = false;
    void samplePointSeriesDetailed(
      "PM25_RH35",
      coordinates.lat,
      coordinates.lon,
      fallbackValue,
      liveWindow
    ).then((result) => {
      if (!cancelled && result.values.length > 0) {
        setSampled(result);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [enabled, coordinates, fallbackValue, liveWindow]);

  return {
    series: sampled?.values ?? getStationFallbackSeries(fallbackValue),
    timestamps: sampled?.timestamps ?? null,
    sourceKind: sampled?.sourceKind ?? "geos-cf-raster",
  };
}

const ExperimentsSandbox = React.memo(function ExperimentsSandbox({
  onApplyToStudio,
  liveWindow,
}: {
  onApplyToStudio: (patch: Partial<SonificationMapping>) => void;
  liveWindow?: LiveUtcWindow;
}) {
  const [expObsIdx, setExpObsIdx] = useState(0);
  const [expDensity, setExpDensity] = useState(0.68);
  const [expBrightness, setExpBrightness] = useState(0.54);
  const [expTempo, setExpTempo] = useState(96);

  const activeObs = observations[expObsIdx] ?? observations[0];
  const { series: sampledSeries, sourceKind, timestamps } = useSampledStationSeries(
    activeObs.coordinates,
    activeObs.value,
    true,
    liveWindow
  );
  const latestLiveValue =
    sourceKind === "backend-temporal" && sampledSeries.length > 0
      ? sampledSeries[sampledSeries.length - 1]!
      : activeObs.value;
  const activeUtcLabel =
    sourceKind === "backend-temporal" && timestamps && timestamps.length > 0
      ? formatUtc(timestamps[timestamps.length - 1]!)
      : formatUtc(activeObs.timestamp);

  const sandboxSpec = useMemo<AudioCompositionSpec>(
    () => ({
      id: `sandbox-${activeObs.id}`,
      title: `${activeObs.coordinates.regionName} Experiment`,
      regionName: activeObs.coordinates.regionName,
      variable: "PM25_RH35",
      series: sampledSeries,
      min: 0,
      max: 140,
      mapping: {
        density: expDensity,
        brightness: expBrightness,
        pitchSensitivity: 0.62,
        spatialSpread: 0.45,
        tempo: expTempo,
        musicalKey: "A minor",
        waveform: "sine",
        volume: 0.72,
      },
      durationSec: 24,
    }),
    [activeObs, sampledSeries, expDensity, expBrightness, expTempo]
  );

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const state = sonificationService.getClockState();
      if (
        state.playbackState !== "playing" ||
        !state.activeCompositionId ||
        state.activeCompositionId.startsWith("sandbox-")
      ) {
        sonificationService.syncPreviewSpec(sandboxSpec);
      }
    }, 45);
    return () => window.clearTimeout(timer);
  }, [sandboxSpec]);

  return (
    <div className="b-container b-experiment">
      <div>
        <h2>Test mapping rules live</h2>
        <p>
          Pick a verified NASA GEOS-CF v2 station, dial how concentration governs pulse density
          and filter timbre, then transfer the mapping into Studio.
        </p>

        <div className="b-field-label" style={{ display: "grid", gap: 6, marginTop: 22 }}>
          <span>Station (NASA GEOS-CF v2)</span>
          <CustomSelect
            value={String(expObsIdx)}
            options={observations.map((obs, idx) => ({
              value: String(idx),
              label: liveWindow
                ? obs.coordinates.regionName
                : `${obs.coordinates.regionName} — ${obs.value.toFixed(1)} ${obs.unit}`,
            }))}
            onChange={(val) => setExpObsIdx(Number(val))}
            searchPlaceholder="Search station or region..."
            ariaLabel="Station (NASA GEOS-CF v2)"
          />
        </div>

        <label>
          <span>Rhythm density</span>
          <strong className="b-tabular">{Math.round(expDensity * 100)}%</strong>
        </label>
        <input
          type="range"
          min={0.1}
          max={1}
          step={0.02}
          value={expDensity}
          onChange={(e) => setExpDensity(Number(e.target.value))}
        />

        <label>
          <span>Timbre brightness</span>
          <strong className="b-tabular">{Math.round(expBrightness * 100)}%</strong>
        </label>
        <input
          type="range"
          min={0.1}
          max={1}
          step={0.02}
          value={expBrightness}
          onChange={(e) => setExpBrightness(Number(e.target.value))}
        />

        <label>
          <span>Tempo</span>
          <strong className="b-tabular">{expTempo} BPM</strong>
        </label>
        <input
          type="range"
          min={60}
          max={152}
          step={2}
          value={expTempo}
          onChange={(e) => setExpTempo(Number(e.target.value))}
        />

        <button
          type="button"
          className="b-button b-button-primary"
          style={{ marginTop: 22 }}
          onClick={() =>
            onApplyToStudio({
              density: expDensity,
              brightness: expBrightness,
              tempo: expTempo,
            })
          }
        >
          <span>Apply mapping in Studio</span>
          <ArrowRight size={14} />
        </button>
      </div>

      <div className="b-sound-panel">
        <h2>{activeObs.coordinates.regionName}</h2>
        <p className="b-muted b-tabular" style={{ marginBottom: 12 }}>
          Surface PM2.5: {latestLiveValue.toFixed(1)} {activeObs.unit} · {activeUtcLabel}
        </p>
        <AudioTransport title={`${activeObs.coordinates.regionName} sandbox`} spec={sandboxSpec} />
        <Waveform spec={sandboxSpec} />
        <div style={{ marginTop: 12 }}>
          <RhythmGrid rows={["PM2.5", "Timbre", "ΔRate"]} spec={sandboxSpec} />
        </div>
      </div>
    </div>
  );
});

function resolveLiveProfile(
  profile: ComparisonProfile,
  sampled: { series: number[]; timestamps: string[] | null; sourceKind: PointSeriesResult["sourceKind"] }
): ComparisonProfile {
  if (
    profile.isIllustrative ||
    sampled.sourceKind !== "backend-temporal" ||
    sampled.series.length === 0 ||
    !sampled.timestamps ||
    sampled.timestamps.length === 0
  ) {
    return profile;
  }
  const latestValue = sampled.series[sampled.series.length - 1] ?? profile.value;
  const latestTs = sampled.timestamps[sampled.timestamps.length - 1];
  return {
    ...profile,
    value: latestValue,
    subtitle: latestTs ? `NASA GEOS-CF v2 · ${formatUtc(latestTs)}` : profile.subtitle,
    badge: latestValue > 75 ? "Elevated" : latestValue > 35 ? "Moderate" : "Lower",
    xLabels: buildUtcXLabels(sampled.timestamps),
  };
}

export default function LearnPage() {
  const router = useRouter();
  const { updateMapping, loadWorkContext, availableTimestamps } = useBreathe();

  const [tab, setTab] = useState<"lessons" | "experiments" | "concepts">("lessons");
  const [cityAId, setCityAId] = useState<string>("beijing-lesson");
  const [cityBId, setCityBId] = useState<string>("vancouver-lesson");
  const [activeAB, setActiveAB] = useState<"a" | "b">("a");
  const [quizAnswer, setQuizAnswer] = useState<string | null>(null);
  const [remoteTimes, setRemoteTimes] = useState<string[] | null>(null);

  useEffect(() => {
    let cancelled = false;
    void fetchDatasetAvailability("geos-cf-v2-aqc").then((avail) => {
      if (!cancelled && avail && avail.availableTimes.length > 0) {
        setRemoteTimes(avail.availableTimes);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const liveWindow = useMemo(() => {
    const candidate =
      remoteTimes && remoteTimes.length > 0
        ? remoteTimes
        : availableTimestamps.some((ts) => !timeSlots.includes(ts))
          ? availableTimestamps
          : null;
    return deriveLatest24hWindow(candidate);
  }, [remoteTimes, availableTimestamps]);

  const rawCityA = COMPARISON_PROFILES.find((c) => c.id === cityAId) ?? COMPARISON_PROFILES[0];
  const rawCityB = COMPARISON_PROFILES.find((c) => c.id === cityBId) ?? COMPARISON_PROFILES[1];

  const sampledA = useSampledStationSeries(
    rawCityA.coordinates,
    rawCityA.value,
    tab === "lessons" && !rawCityA.isIllustrative,
    liveWindow
  );
  const sampledB = useSampledStationSeries(
    rawCityB.coordinates,
    rawCityB.value,
    tab === "lessons" && !rawCityB.isIllustrative,
    liveWindow
  );

  const cityA = useMemo(() => resolveLiveProfile(rawCityA, sampledA), [rawCityA, sampledA]);
  const cityB = useMemo(() => resolveLiveProfile(rawCityB, sampledB), [rawCityB, sampledB]);

  const cityASeries = cityA.isIllustrative ? cityA.series : sampledA.series;
  const cityBSeries = cityB.isIllustrative ? cityB.series : sampledB.series;

  const specA = useMemo(() => buildProfileSpec(cityA, cityASeries), [cityA, cityASeries]);
  const specB = useMemo(() => buildProfileSpec(cityB, cityBSeries), [cityB, cityBSeries]);

  const mysterySpec = useMemo<AudioCompositionSpec>(
    () => ({
      id: "concept-mystery-hanoi",
      title: "Mystery Basin Sample",
      regionName: "Unknown Region",
      variable: "PM25_RH35",
      series: [92, 108, 120, 125, 114, 104, 96, 110],
      min: 0,
      max: 140,
      mapping: {
        density: 0.78,
        brightness: 0.7,
        pitchSensitivity: 0.65,
        spatialSpread: 0.45,
        tempo: 112,
        musicalKey: "D minor",
        waveform: "sine",
        volume: 0.72,
      },
      durationSec: 20,
    }),
    []
  );

  const applySandboxToStudio = React.useCallback(
    (patch: Partial<SonificationMapping>) => {
      updateMapping(patch);
      router.push("/studio");
    },
    [updateMapping, router]
  );

  return (
    <div className="b-page">
      <div className="b-container b-learn-top b-workspace-intro">
        <div>
          <h1>Learning Lab</h1>
          <p>Contrast atmospheric baselines side by side and hear how data patterns map to rhythm and pitch.</p>
        </div>
        <DataBadge tone="illustrative" label="Illustrative example + NASA GEOS-CF v2" />
      </div>

      <div className="b-container b-learn-tabs" role="tablist" aria-label="Learning sections">
        {(["lessons", "experiments", "concepts"] as const).map((item) => (
          <button
            key={item}
            type="button"
            role="tab"
            aria-selected={tab === item}
            className={tab === item ? "is-active" : undefined}
            onClick={() => setTab(item)}
          >
            {item[0].toUpperCase() + item.slice(1)}
          </button>
        ))}
      </div>

      {tab === "lessons" && (
        <div className="b-learn-grid b-container">
          <div className="b-lesson-content">
            <h2>How two cities compare acoustically</h2>
            <p className="b-muted">
              Select two atmospheric profiles and listen to how concentration and temporal variability alter pulse density and pitch.
            </p>

            <div className="b-lesson-meta-line b-tabular">
              <Clock size={12} />
              <span>10 min · Beginner ·{" "}
                {cityA.isIllustrative || cityB.isIllustrative
                  ? "Illustrative baseline comparison"
                  : "Verified NASA GEOS-CF v2"}
              </span>
            </div>

            <div className="b-compare-selectors">
              <div className="b-compare-selector-field">
                <span className="b-compare-selector-label">Region A</span>
                <CustomSelect
                  value={cityAId}
                  options={COMPARISON_PROFILES.map((p) => ({
                    value: p.id,
                    label: p.label,
                  }))}
                  onChange={setCityAId}
                  compact
                  searchPlaceholder="Search region A..."
                  ariaLabel="Select Region A"
                />
              </div>

              <div className="b-compare-selector-field">
                <span className="b-compare-selector-label">Region B</span>
                <CustomSelect
                  value={cityBId}
                  options={COMPARISON_PROFILES.map((p) => ({
                    value: p.id,
                    label: p.label,
                  }))}
                  onChange={setCityBId}
                  compact
                  searchPlaceholder="Search region B..."
                  ariaLabel="Select Region B"
                />
              </div>
            </div>

            <div className="b-city-list">
              <div className="b-city-row">
                <div className="b-city-info">
                  <MapPin size={15} />
                  <h3>{cityA.title}</h3>
                  <small>{cityA.subtitle}</small>
                  <strong>
                    {cityA.value.toFixed(1)} <span>{cityA.unit}</span>
                  </strong>
                  <em className={cityA.value < 35 ? "is-good" : undefined}>{cityA.badge}</em>
                </div>
                <MiniSeriesChart
                  series={cityASeries}
                  labelId={`a-${cityA.id}`}
                  xLabels={cityA.xLabels}
                />
              </div>

              <div className="b-city-row">
                <div className="b-city-info">
                  <MapPin size={15} />
                  <h3>{cityB.title}</h3>
                  <small>{cityB.subtitle}</small>
                  <strong>
                    {cityB.value.toFixed(1)} <span>{cityB.unit}</span>
                  </strong>
                  <em className={cityB.value < 35 ? "is-good" : undefined}>{cityB.badge}</em>
                </div>
                <MiniSeriesChart
                  series={cityBSeries}
                  labelId={`b-${cityB.id}`}
                  xLabels={cityB.xLabels}
                />
              </div>
            </div>

            <div className="b-compare-player">
              <div className="b-compare-player-head">
                <strong>Hear the contrast</strong>
                <div className="b-segmented" role="group" aria-label="Switch A/B city profile">
                  {(
                    [
                      { key: "a", label: cityA.title.split(",")[0] },
                      { key: "b", label: cityB.title.split(",")[0] },
                    ] as const
                  ).map((item) => (
                    <button
                      key={item.key}
                      type="button"
                      className={activeAB === item.key ? "is-active" : undefined}
                      onClick={() => setActiveAB(item.key)}
                      title={item.label}
                    >
                      <span>{item.label}</span>
                    </button>
                  ))}
                </div>
              </div>

              <AudioTransport
                compact
                title={`${(activeAB === "a" ? cityA : cityB).title} · ${(
                  activeAB === "a" ? cityA : cityB
                ).value.toFixed(1)} µg/m³`}
                spec={activeAB === "a" ? specA : specB}
              />
            </div>
          </div>

          <aside className="b-learn-aside">
            <h2>From data to sound</h2>
            <p>Each atmospheric quantity shapes a distinct musical parameter without conflating units.</p>

            <div className="b-method-steps">
              <div className="b-method-step">
                <span className="b-step-idx b-tabular">01</span>
                <div>
                  <strong>Surface PM2.5 (µg/m³) → Rhythm</strong>
                  <span>Higher particle loading increases pulse event density.</span>
                </div>
              </div>
              <div className="b-method-step">
                <span className="b-step-idx b-tabular">02</span>
                <div>
                  <strong>Temporal slope (Δ) → Pitch</strong>
                  <span>Diurnal rises and falls transpose pitch excursion.</span>
                </div>
              </div>
              <div className="b-method-step">
                <span className="b-step-idx b-tabular">03</span>
                <div>
                  <strong>Column AOD (dimensionless) → Timbre</strong>
                  <span>Independent optical column attenuation modulates brightness when available.</span>
                </div>
              </div>
            </div>

            <div className="b-think-card">
              <Lightbulb size={16} />
              <div>
                <strong>Think about it</strong>
                <p>
                  Why is surface PM2.5 (µg/m³) never equated to dimensionless Aerosol Optical Depth
                  (AOD) or index scores (AQI) in scientific sonification?
                </p>
              </div>
            </div>
          </aside>
        </div>
      )}

      {tab === "experiments" && (
        <ExperimentsSandbox onApplyToStudio={applySandboxToStudio} liveWindow={liveWindow} />
      )}

      {tab === "concepts" && (
        <div className="b-container b-concepts">
          <div>
            <span>METRIC 01</span>
            <h2>PM2.5</h2>
            <p>
              Fine particulate matter ≤ 2.5 micrometers near Earth&apos;s surface measured at 35%
              relative humidity in µg/m³ by NASA GMAO GEOS-CF v2.
            </p>
          </div>
          <div>
            <span>METRIC 02</span>
            <h2>Column AOD</h2>
            <p>
              Dimensionless Aerosol Optical Depth integrates vertical light extinction through the
              full atmospheric column — never substitute AOD for ground µg/m³ or AQI.
            </p>
          </div>
          <div>
            <span>EAR TEST</span>
            <h2>Listen</h2>
            <p style={{ marginBottom: 10 }}>
              Audition the basin sample and identify its particle loading regime:
            </p>
            <AudioTransport compact title="Mystery basin signal" spec={mysterySpec} />
            <div style={{ display: "flex", gap: 6, marginTop: 10, flexWrap: "wrap" }}>
              <button
                type="button"
                className={`b-inline-tool ${quizAnswer === "dense" ? "is-active" : ""}`}
                onClick={() => setQuizAnswer("dense")}
              >
                <Volume2 size={12} /> Dense urban
              </button>
              <button
                type="button"
                className={`b-inline-tool ${quizAnswer === "clean" ? "is-active" : ""}`}
                onClick={() => setQuizAnswer("clean")}
              >
                Clean ocean
              </button>
            </div>
            {quizAnswer && (
              <p className="b-micro" style={{ marginTop: 8, color: "var(--green-dark)" }}>
                <CheckCircle2 size={12} style={{ display: "inline", verticalAlign: "-2px" }} />{" "}
                {quizAnswer === "dense"
                  ? "Correct — dense step probability (0.78) reflects elevated ~115 µg/m³ loading."
                  : "Notice the dense rhythmic cells & higher tempo — characteristic of elevated PM2.5."}
              </p>
            )}
          </div>
        </div>
      )}

      <section className="b-container b-gallery-teaser">
        <div className="b-between">
          <div>
            <h2>Geographic sound works</h2>
          </div>
          <Link href="/gallery" className="b-text-arrow">
            <span>Browse all works</span>
            <ArrowRight size={14} />
          </Link>
        </div>

        <p>Open any curated work directly inside Studio with its exact polygon and mapping restored.</p>

        <div className="b-teaser-grid">
          {galleryWorks.slice(0, 3).map((work) => (
            <Link
              key={work.id}
              href="/studio"
              onClick={() => loadWorkContext(work, "flat")}
            >
              <MapArtworkThumbnail
                center={work.center}
                zoom={work.zoom}
                polygon={work.polygon}
                boundaryGeometry={work.boundaryGeometry}
                territoryCode={work.territoryCode}
                variable={work.variable}
                timeIndex={work.timeIndex}
                seriesPreview={work.seriesPreview}
                title={work.title}
                regionLabel={work.region}
              />
              <div>
                <h3>{work.title}</h3>
                <span>
                  {work.region} · {work.musicalKey}
                </span>
                <ArrowRight size={14} />
              </div>
            </Link>
          ))}
        </div>
      </section>

      <SiteFooter />
    </div>
  );
}
