import { apiGet, apiPatch } from "./client";

export interface AppSetting {
  key: string;
  /** "bool" is a switch whose value is 0 (off) or 1 (on); PATCH sends 0 or 1. */
  type: "int" | "bool";
  label: string;
  help: string;
  unit: string;
  value: number;
  min: number;
  max: number;
  category: string;
}

export const getSettings = () => apiGet<AppSetting[]>("/api/settings");

export const updateSettings = (updates: Record<string, number>) =>
  apiPatch<AppSetting[]>("/api/settings", updates);
