import { create } from "zustand";

export type ToastVariant = "info" | "success" | "warning" | "error";

export interface ToastItem {
  id: string;
  variant: ToastVariant;
  message: string;
  durationMs: number;
}

interface ToastStoreState {
  items: ToastItem[];
  push: (variant: ToastVariant, message: string, durationMs?: number) => string;
  dismiss: (id: string) => void;
  clear: () => void;
}

let toastSeq = 0;
const timers = new Map<string, number>();

export const useToastStore = create<ToastStoreState>((set, get) => ({
  items: [],

  push: (variant, message, durationMs) => {
    const id = `toast_${Date.now()}_${++toastSeq}`;
    const timeoutMs =
      durationMs ?? (variant === "error" || variant === "warning" ? 4200 : 3000);

    set((state) => {
      const next = [...state.items, { id, variant, message, durationMs: timeoutMs }];
      // Cap stacked toasts to keep UI clean
      if (next.length > 4) {
        const evicted = next.slice(0, next.length - 4);
        for (const item of evicted) {
          const t = timers.get(item.id);
          if (t !== undefined) {
            window.clearTimeout(t);
            timers.delete(item.id);
          }
        }
        return { items: next.slice(-4) };
      }
      return { items: next };
    });

    if (timeoutMs > 0 && typeof window !== "undefined") {
      const timer = window.setTimeout(() => {
        timers.delete(id);
        get().dismiss(id);
      }, timeoutMs);
      timers.set(id, timer);
    }

    return id;
  },

  dismiss: (id) => {
    const t = timers.get(id);
    if (t !== undefined) {
      window.clearTimeout(t);
      timers.delete(id);
    }
    set((state) => ({
      items: state.items.filter((item) => item.id !== id),
    }));
  },

  clear: () => {
    for (const t of timers.values()) {
      window.clearTimeout(t);
    }
    timers.clear();
    set({ items: [] });
  },
}));

export const toast = {
  info: (message: string, durationMs?: number) =>
    useToastStore.getState().push("info", message, durationMs),
  success: (message: string, durationMs?: number) =>
    useToastStore.getState().push("success", message, durationMs),
  warning: (message: string, durationMs?: number) =>
    useToastStore.getState().push("warning", message, durationMs),
  error: (message: string, durationMs?: number) =>
    useToastStore.getState().push("error", message, durationMs),
};
