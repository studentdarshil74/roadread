import { apiGet, BASE } from "@/lib/api";
import type { VideoOverlayMetadata } from "@/types";

export const videoApi = {
  getOverlayMetadata: (projectId: string) =>
    apiGet<VideoOverlayMetadata>(`/projects/${projectId}/video`),

  uploadImage: async (projectId: string, file: File, referenceWidthM?: number): Promise<VideoOverlayMetadata> => {
    const form = new FormData();
    form.append("file", file);
    if (referenceWidthM) {
      form.append("reference_width_m", referenceWidthM.toString());
    }
    const res = await fetch(`${BASE}/projects/${projectId}/upload`, {
      method: "POST",
      body: form,
    });
    if (!res.ok) throw new Error("Upload failed");
    return res.json();
  },

  updateMeasurements: async (
    projectId: string,
    payload: { roadWidth: number; leftLane?: number; kerbToKerb?: number; confidence?: number }
  ): Promise<VideoOverlayMetadata> => {
    const res = await fetch(`${BASE}/projects/${projectId}/measurements`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error("Failed to update measurements");
    return res.json();
  },
};