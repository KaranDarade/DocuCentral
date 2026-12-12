import { create } from "zustand";

interface OrgUIState {
  activeOrgId: string | null;
  mobileNavOpen: boolean;
  setActiveOrgId: (orgId: string | null) => void;
  setMobileNavOpen: (open: boolean) => void;
}

/**
 * UI-only state store. Authentication secrets are NEVER stored here or in localStorage;
 * session authentication uses HttpOnly cookies managed by FastAPI.
 */
export const useOrgStore = create<OrgUIState>((set) => ({
  activeOrgId: null,
  mobileNavOpen: false,
  setActiveOrgId: (orgId) => set({ activeOrgId: orgId }),
  setMobileNavOpen: (open) => set({ mobileNavOpen: open }),
}));
