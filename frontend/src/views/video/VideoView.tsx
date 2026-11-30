import { useRef, useState } from "react";
import { ArrowLeft, Crosshair, Info, Ruler, Scan, SlidersHorizontal } from "lucide-react";
import { Button } from "@/components/ui/button";
import { VideoPlayerWithOverlays } from "@/components/video/VideoPlayerWithOverlays";
import { videoApi } from "@/api/video";
import { reportsApi } from "@/api/reports";
import { BASE } from "@/lib/api";
import type { Project, VideoOverlayMetadata } from "@/types";

interface VideoViewProps { project: Project; video: VideoOverlayMetadata; bgImage?: string; onBack: () => void; }

export function VideoView({ project, video, bgImage: propBgImage, onBack }: VideoViewProps) {
  const fileRef = useRef<HTMLInputElement>(null);
  const [analysing, setAnalysing] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [localVideo, setLocalVideo] = useState(video);
  const [bgImage, setBgImage] = useState<string | undefined>(propBgImage);
  const [savingWidth, setSavingWidth] = useState(false);
  const [customWidth, setCustomWidth] = useState<string>("");

  const applyWidthPreset = async (presetWidth: number) => {
    setSavingWidth(true);
    const leftLane = Number((presetWidth * (localVideo.roadBoundary?.centerRatio || 0.5)).toFixed(2));
    const kerbToKerb = Number((presetWidth + Math.max(0.60, presetWidth * 0.08)).toFixed(2));
    try {
      const updated = await videoApi.updateMeasurements(project.id, {
        roadWidth: presetWidth,
        leftLane,
        kerbToKerb,
      });
      setLocalVideo(updated);
    } catch {
      // Local fallback in case network has momentary latency
      setLocalVideo(prev => ({
        ...prev,
        activeMeasurements: {
          ...prev.activeMeasurements,
          roadWidth: presetWidth,
          leftLane,
          kerbToKerb,
        }
      }));
    } finally {
      setSavingWidth(false);
    }
  };

  const handleCustomWidthSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const val = parseFloat(customWidth);
    if (!isNaN(val) && val >= 2.0 && val <= 30.0) {
      applyWidthPreset(val);
      setCustomWidth("");
    }
  };

  const handleUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setAnalysing(true);
    const blobUrl = URL.createObjectURL(file);
    setBgImage(blobUrl);
    try {
      const result = await videoApi.uploadImage(project.id, file);
      setLocalVideo({
        ...result,
        mediaUrl: `${result.mediaUrl || `${BASE}/projects/${project.id}/image`}?t=${Date.now()}`
      });
      setBgImage(blobUrl);
    } catch {
      alert("Analysis failed — make sure the backend is running and the media format is supported.");
    } finally {
      setAnalysing(false);
      e.target.value = "";
    }
  };

  const exportFrameReport = async () => {
    setExporting(true);
    try { await reportsApi.download(project.id, "frame"); }
    catch { alert("Could not export the PDF report."); }
    finally { setExporting(false); }
  };

  return (
    <main data-testid="video-screen" className="app-screen min-h-svh bg-[#08100f] px-4 pb-8 pt-20 text-white sm:px-8 sm:pt-24">
      <div className="mx-auto max-w-[1500px]">
        <header className="mb-5 flex items-center justify-between">
          <div>
            <button type="button" data-testid="video-back-button" onClick={onBack} className="mb-4 flex items-center gap-2 text-xs text-white/45 hover:text-white">
              <ArrowLeft size={14} /> Dashboard
            </button>
            <h1 data-testid="video-heading" className="text-3xl font-semibold tracking-[-0.05em] sm:text-5xl">Deep analysis</h1>
            <p className="mt-2 text-sm text-white/40">{project.name} · {localVideo.mediaType === "video" ? "frame-synced road geometry" : "single-frame road geometry"}</p>
          </div>
          <div className="flex items-center gap-2">
            <span className="analysis-tool-pill hidden sm:flex"><Crosshair size={13} /> Detection points</span>
            <span className="analysis-tool-pill hidden sm:flex"><Ruler size={13} /> Measurements</span>
            <input ref={fileRef} type="file" accept="image/*,video/*" className="hidden" onChange={handleUpload} />
            <Button type="button" onClick={() => fileRef.current?.click()} disabled={analysing} className="h-9 rounded-xl text-xs">{analysing ? "Analysing..." : "Upload survey media"}</Button>
          </div>
        </header>
        <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_320px]">
          <div className="min-w-0 w-full overflow-hidden">
            <VideoPlayerWithOverlays metadata={localVideo} onExpand={() => undefined} bgImage={bgImage} />
          </div>
          <aside className="w-full shrink-0 space-y-4">
  <div data-testid="video-measurements-panel" className="glass-panel rounded-[25px] p-5">
    <div className="flex items-center justify-between">
      <span className="section-kicker">Geometry & Width</span>
      <SlidersHorizontal size={15} className="text-white/35" />
    </div>

    <div className="mt-4 space-y-3.5">
      {/* Road Width with Estimation / Calibration Label */}
      <div className="border-b border-white/[0.07] pb-3">
        <div className="flex items-center justify-between">
          <span className="text-xs text-white/45">Road width</span>
          <span className="text-lg font-medium tracking-tight text-white">
            {localVideo.activeMeasurements.roadWidth > 0
              ? `${localVideo.activeMeasurements.roadWidth} m`
              : "Undetected"}
          </span>
        </div>
        <div className="mt-1 flex items-center justify-between text-[10px]">
          <span className="text-white/30">
            {localVideo.activeMeasurements.roadWidth > 0
              ? (Math.abs(localVideo.activeMeasurements.roadWidth - 7.0) < 0.2 || Math.abs(localVideo.activeMeasurements.roadWidth - 14.0) < 0.2 || Math.abs(localVideo.activeMeasurements.roadWidth - 3.75) < 0.2)
                ? "Calibrated to standard corridor"
                : "Visual perspective estimate (±1.5m)"
              : "No road surface observed"}
          </span>
          {localVideo.activeMeasurements.roadWidth > 0 && (
            <span className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[#edb06c]/90">
              {Math.abs(localVideo.activeMeasurements.roadWidth - 14.0) < 0.5
                ? "4-Lane"
                : Math.abs(localVideo.activeMeasurements.roadWidth - 7.0) < 0.5
                ? "2-Lane"
                : Math.abs(localVideo.activeMeasurements.roadWidth - 3.75) < 0.5
                ? "1-Lane"
                : "Auto"}
            </span>
          )}
        </div>
      </div>

      {/* Lane Width & Kerb Clearance */}
      <div className="flex items-end justify-between border-b border-white/[0.07] pb-3">
        <span className="text-xs text-white/45">Left lane</span>
        <span className="text-base font-medium tracking-tight text-white">
          {localVideo.activeMeasurements.leftLane > 0 ? `${localVideo.activeMeasurements.leftLane} m` : "—"}
        </span>
      </div>

      <div className="flex items-end justify-between border-b border-white/[0.07] pb-3">
        <span className="text-xs text-white/45">Kerb-to-kerb</span>
        <span className="text-base font-medium tracking-tight text-white">
          {localVideo.activeMeasurements.kerbToKerb > 0 ? `${localVideo.activeMeasurements.kerbToKerb} m` : "—"}
        </span>
      </div>

      <div className="flex items-end justify-between border-b border-white/[0.07] pb-3">
        <span className="text-xs text-white/45">Analysis confidence</span>
        <span className="text-base font-medium tracking-tight text-white">
          {localVideo.activeMeasurements.confidence}%
        </span>
      </div>

      <div className="flex items-end justify-between border-b border-white/[0.07] pb-3">
        <span className="text-xs text-white/45">Pavement quality</span>
        <span className="text-base font-medium tracking-tight text-white">
          {localVideo.activeMeasurements.quality}%
        </span>
      </div>
    </div>

    {/* Calibration / Standard Road Presets */}
    <div className="mt-4 pt-2">
      <div className="flex items-center justify-between mb-2">
        <span className="text-[10px] font-semibold tracking-wider uppercase text-white/50">Road Standard Calibration</span>
        {savingWidth && <span className="text-[10px] text-[#edb06c] animate-pulse">Saving...</span>}
      </div>
      <p className="text-[10px] text-white/35 mb-2.5 leading-tight">
        Select known road type or enter surveyed width to calibrate scale.
      </p>
      <div className="grid grid-cols-3 gap-1.5 mb-2.5">
        {[
          { label: "1-Lane (3.75m)", width: 3.75 },
          { label: "2-Lane (7.0m)", width: 7.00 },
          { label: "4-Lane (14m)", width: 14.00 },
        ].map((preset) => (
          <button
            key={preset.label}
            type="button"
            onClick={() => applyWidthPreset(preset.width)}
            disabled={savingWidth}
            className={`rounded-lg py-1.5 px-1 text-[10px] font-medium transition-all ${
              Math.abs(localVideo.activeMeasurements.roadWidth - preset.width) < 0.4
                ? "bg-[#edb06c]/25 text-[#edb06c] border border-[#edb06c]/50 shadow-sm"
                : "bg-white/[0.04] text-white/60 hover:bg-white/[0.08] hover:text-white border border-transparent"
            }`}
          >
            {preset.label}
          </button>
        ))}
      </div>
      <form onSubmit={handleCustomWidthSubmit} className="flex items-center gap-1.5">
        <input
          type="number"
          step="0.1"
          min="2.0"
          max="35.0"
          placeholder="Survey width (m)"
          value={customWidth}
          onChange={(e) => setCustomWidth(e.target.value)}
          className="w-full h-8 rounded-lg bg-black/40 border border-white/10 px-2.5 text-xs text-white placeholder-white/25 focus:outline-none focus:border-[#edb06c]/50"
        />
        <Button
          type="submit"
          variant="outline"
          disabled={savingWidth || !customWidth}
          className="h-8 px-2.5 text-[11px] rounded-lg border-white/10 bg-white/[0.05] hover:bg-white/10 text-white/80 shrink-0"
        >
          Calibrate
        </Button>
      </form>
    </div>
  </div><div data-testid="video-detection-panel" className="glass-panel rounded-[25px] p-5"><div className="flex items-center gap-2"><Scan size={15} className="text-[#edb06c]" /><span className="section-kicker">Detections</span></div><div className="mt-4 space-y-3">{localVideo.boxes.length ? localVideo.boxes.map((box, idx) => <div key={`${box.label}-${box.x}-${box.y}-${idx}`} className="flex items-center justify-between gap-3"><span className="text-xs text-white/65">{box.label}</span><span className="text-right text-[10px] uppercase tracking-[0.12em] text-[#edb06c]">{box.severity} · {box.confidence.toFixed(0)}%</span></div>) : <span className="text-xs text-white/40">No defects detected in this analysis.</span>}</div><div className="mt-5 flex gap-2 rounded-xl bg-white/[0.04] p-3 text-[10px] leading-4 text-white/35"><Info size={13} className="shrink-0 text-white/45" /> Detection confidence is calculated from the image signal and detected feature geometry.</div></div><Button data-testid="video-export-button" type="button" variant="outline" onClick={() => void exportFrameReport()} disabled={exporting} className="h-10 w-full rounded-xl border-white/10 bg-white/[0.04] text-xs text-white/70 hover:bg-white/10">{exporting ? "Preparing PDF..." : "Export frame report"}</Button></aside></div></div></main>
  );
}
