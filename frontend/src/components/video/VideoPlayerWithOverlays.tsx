import { useEffect, useMemo, useRef, useState } from "react";
import { Pause, Play, ScanLine, Volume2, VolumeX } from "lucide-react";
import type { MeasurementOverlay, VideoOverlayMetadata } from "@/types";

interface VideoPlayerWithOverlaysProps {
  metadata: VideoOverlayMetadata;
  compact?: boolean;
  onExpand?: () => void;
  bgImage?: string;
}
const roadImage = "https://images.unsplash.com/photo-1585652516863-fbc02c1c206e?auto=format&fit=crop&w=1800&q=88";

export function VideoPlayerWithOverlays({ metadata, compact = false, onExpand, bgImage }: VideoPlayerWithOverlaysProps) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(true);
  const [progress, setProgress] = useState(0);
  const [currentSeconds, setCurrentSeconds] = useState(0);
  const [measurement, setMeasurement] = useState<MeasurementOverlay>(metadata.activeMeasurements);
  const isVideo = metadata.mediaType === "video";
  const boundary = metadata.roadBoundary;

  useEffect(() => {
    setMeasurement(metadata.activeMeasurements);
    if (!isVideo) {
      setPlaying(false); setProgress(0); setCurrentSeconds(0);
    }
  }, [metadata.activeMeasurements, isVideo]);

  const togglePlay = async () => {
    if (!isVideo || !videoRef.current) return;
    try {
      if (videoRef.current.paused) { await videoRef.current.play(); setPlaying(true); }
      else { videoRef.current.pause(); setPlaying(false); }
    } catch { setPlaying(false); }
  };
  const handleTimeUpdate = () => {
    const element = videoRef.current;
    if (!element || !element.duration) return;
    setCurrentSeconds(element.currentTime); setProgress((element.currentTime / element.duration) * 100);
  };
  const seek = (value: number) => {
    setProgress(value);
    if (videoRef.current?.duration) videoRef.current.currentTime = (value / 100) * videoRef.current.duration;
  };
  const progressLabel = useMemo(() => {
    const total = Math.max(0, Math.floor(currentSeconds)); const minutes = Math.floor(total / 60); const seconds = total % 60;
    return `${String(minutes).padStart(2,"0")}:${String(seconds).padStart(2,"0")}`;
  }, [currentSeconds]);

  const geometryVisible = Boolean(boundary && boundary.confidence > 0);
  const leftTop = boundary?.leftTopX ?? 38; const leftBottom = boundary?.leftBottomX ?? 7;
  const rightTop = boundary?.rightTopX ?? 62; const rightBottom = boundary?.rightBottomX ?? 93;
  const topY = boundary?.topY ?? 52; const bottomY = boundary?.bottomY ?? 97;
  const badgeX = (leftTop + rightTop + leftBottom + rightBottom) / 4;

  const mediaSrc = useMemo(() => {
    if (bgImage) return bgImage;
    if (metadata.mediaUrl) {
      return metadata.mediaUrl.includes("?") ? metadata.mediaUrl : `${metadata.mediaUrl}?t=${Date.now()}`;
    }
    return roadImage;
  }, [bgImage, metadata.mediaUrl]);

  return <div data-testid="video-analysis-player" className={`video-stage relative w-full overflow-hidden rounded-[28px] bg-[#16201f] shadow-2xl ${compact ? "aspect-[16/9] min-h-[320px]" : "aspect-[16/10] max-h-[calc(100vh-210px)] min-h-[460px]"}`}>
    {isVideo && metadata.mediaUrl ? <video ref={videoRef} src={metadata.mediaUrl} muted={muted} playsInline preload="metadata" onTimeUpdate={handleTimeUpdate} onPlay={()=>setPlaying(true)} onPause={()=>setPlaying(false)} onEnded={()=>setPlaying(false)} className="absolute inset-0 h-full w-full object-cover opacity-75" /> : <img key={mediaSrc} src={mediaSrc} alt="Uploaded road survey" className="absolute inset-0 h-full w-full object-cover opacity-75" />}
    <div className="video-tint absolute inset-0" />
    {geometryVisible && <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="pointer-events-none absolute inset-0 h-full w-full" aria-label="Detected road boundary overlay">
      <defs>
        <linearGradient id="roadCorridorGrad" x1="0%" y1="100%" x2="0%" y2="0%">
          <stop offset="0%" stopColor="#38ef7d" stopOpacity="0.14" />
          <stop offset="60%" stopColor="#11998e" stopOpacity="0.08" />
          <stop offset="100%" stopColor="#11998e" stopOpacity="0.01" />
        </linearGradient>
        <linearGradient id="kerbLineGrad" x1="0%" y1="0%" x2="0%" y2="100%">
          <stop offset="0%" stopColor="#38ef7d" stopOpacity="0.3" />
          <stop offset="100%" stopColor="#38ef7d" stopOpacity="0.95" />
        </linearGradient>
      </defs>

      {/* Free-form perspective road polygon highlighting the active carriageway */}
      <polygon
        points={`${leftTop},${topY} ${rightTop},${topY} ${rightBottom},${bottomY} ${leftBottom},${bottomY}`}
        fill="url(#roadCorridorGrad)"
      />

      {/* Outer Road Edges / Curbs */}
      <line
        x1={leftTop}
        y1={topY}
        x2={leftBottom}
        y2={bottomY}
        stroke="url(#kerbLineGrad)"
        strokeWidth="0.45"
        strokeLinecap="round"
      />
      <line
        x1={rightTop}
        y1={topY}
        x2={rightBottom}
        y2={bottomY}
        stroke="url(#kerbLineGrad)"
        strokeWidth="0.45"
        strokeLinecap="round"
      />

      {/* Single clean road width span bar across the lower road corridor */}
      {measurement.roadWidth > 0 && (
        <g>
          {/* Edge ticks */}
          <line
            x1={leftBottom + (rightBottom - leftBottom) * 0.04}
            y1={bottomY - 6.5}
            x2={leftBottom + (rightBottom - leftBottom) * 0.04}
            y2={bottomY - 2.5}
            stroke="#38ef7d"
            strokeWidth="0.4"
          />
          <line
            x1={rightBottom - (rightBottom - leftBottom) * 0.04}
            y1={bottomY - 6.5}
            x2={rightBottom - (rightBottom - leftBottom) * 0.04}
            y2={bottomY - 2.5}
            stroke="#38ef7d"
            strokeWidth="0.4"
          />
          {/* Transverse width span line */}
          <line
            x1={leftBottom + (rightBottom - leftBottom) * 0.04}
            y1={bottomY - 4.5}
            x2={rightBottom - (rightBottom - leftBottom) * 0.04}
            y2={bottomY - 4.5}
            stroke="#38ef7d"
            strokeWidth="0.35"
            strokeDasharray="2 1.2"
          />
        </g>
      )}
    </svg>}
    <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="pointer-events-none absolute inset-0 h-full w-full">
      {metadata.boxes.map((box, idx) => {
        const labelText = `${box.label} ${box.confidence.toFixed(0)}%`;
        const charWidth = 1.35;
        const badgeW = Math.max(12, labelText.length * charWidth + 2);
        const badgeH = 3.8;
        const badgeX = Math.min(Math.max(0.5, box.x), 100 - badgeW - 0.5);
        const badgeY = box.y > badgeH + 1.2 ? box.y - badgeH - 0.6 : box.y + box.height + 0.6;
        return (
          <g key={`${box.label}-${box.x}-${box.y}-${idx}`}>
            <rect
              x={box.x}
              y={box.y}
              width={box.width}
              height={box.height}
              fill="rgba(237,111,97,0.08)"
              stroke="#edb06c"
              strokeWidth="0.32"
              rx="0.5"
            />
            <rect
              x={badgeX}
              y={badgeY}
              width={badgeW}
              height={badgeH}
              rx="0.8"
              fill="rgba(16, 28, 24, 0.92)"
              stroke="#edb06c"
              strokeWidth="0.25"
            />
            <text
              x={badgeX + badgeW / 2}
              y={badgeY + badgeH / 2 + 1.0}
              textAnchor="middle"
              fontSize="1.9"
              fontWeight="600"
              fill="#ffd699"
            >
              {labelText}
            </text>
          </g>
        );
      })}
      {metadata.points.map((point, idx) => <circle key={`${point.label}-${point.x}-${point.y}-${idx}`} cx={point.x} cy={point.y} r="0.8" fill="#b8e986" stroke="#10241d" strokeWidth="0.3" />)}
    </svg>
    {measurement.roadWidth > 0 && geometryVisible && (
      <div
        style={{ left: `${badgeX}%`, top: `${bottomY - 4.5}%`, transform: "translate(-50%, -50%)" }}
        className="pointer-events-none absolute flex items-center gap-1.5 rounded-full border border-[#38ef7d]/70 bg-[#0d1f18]/90 px-3 py-0.5 text-[10px] font-semibold text-[#86efac] shadow-xl backdrop-blur-md"
      >
        <span className="h-1.5 w-1.5 rounded-full bg-[#38ef7d] animate-pulse" />
        <span>{measurement.roadWidth.toFixed(2)} m</span>
        <span className="text-white/40 font-normal">|</span>
        <span className="text-white/60 font-normal text-[9px] uppercase tracking-wider">Road Width</span>
      </div>
    )}
    <div className="absolute left-4 top-4 flex items-center gap-2 rounded-full border border-white/10 bg-[#101918]/65 px-3 py-1.5 text-[10px] font-semibold uppercase tracking-[0.15em] text-white/70 backdrop-blur-md"><span className="live-dot" /> {isVideo ? "Video analysis" : "Image analysis"}</div>
    <div className="absolute right-4 top-4"><button type="button" data-testid="video-scan-mode-button" onClick={onExpand} aria-label="Open deep analysis" className="glass-control flex h-9 w-9 items-center justify-center rounded-full text-white"><ScanLine size={15}/></button></div>
    <div className="absolute bottom-0 left-0 right-0 bg-gradient-to-t from-[#08100f] via-[#08100f]/75 to-transparent px-4 pb-4 pt-20 sm:px-6 sm:pb-6">
      <div className="mb-3 flex items-end justify-between"><div><div className="text-[11px] uppercase tracking-[0.15em] text-white/45">{isVideo ? `Frame ${measurement.frame.toLocaleString("en-IN")}` : "Uploaded image"}</div><div className="mt-1 text-sm font-medium text-white">{isVideo ? "Road survey footage" : "Road survey image"}</div></div><div className="text-right"><div className="text-lg font-semibold tracking-tight text-white">{measurement.confidence.toFixed(1)}%</div><div className="text-[10px] uppercase tracking-[0.14em] text-white/40">confidence</div></div></div>
      {isVideo && <input data-testid="video-timeline-input" aria-label="Video timeline" type="range" min="0" max="100" value={progress} onChange={e=>seek(Number(e.target.value))} className="video-range w-full" />}
      {isVideo ? <div className="mt-3 flex items-center gap-3"><button type="button" data-testid="video-play-toggle-button" aria-label={playing ? "Pause road footage" : "Play road footage"} onClick={()=>void togglePlay()} className="flex h-9 w-9 items-center justify-center rounded-full bg-white text-[#0d1917]">{playing?<Pause size={15} fill="currentColor"/>:<Play size={15} fill="currentColor"/>}</button><span className="text-[11px] tabular-nums text-white/60">{progressLabel} / {metadata.duration}</span><div className="ml-auto flex items-center gap-3"><span className="hidden text-[10px] uppercase tracking-[0.14em] text-white/35 sm:inline">{metadata.resolution} · {metadata.fps} FPS</span><button type="button" onClick={()=>setMuted(v=>!v)} className="text-white/70">{muted?<VolumeX size={16}/>:<Volume2 size={16}/>}</button></div></div> : <div className="mt-3 flex items-center justify-between text-[10px] uppercase tracking-[0.14em] text-white/35"><span>Single-frame analysis</span><span>{metadata.resolution}</span></div>}
    </div>
  </div>;
}
