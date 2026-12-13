import { create } from 'zustand';
import { getOrCreateDevSingleton } from '@/store/devSingleton';

export interface RequestEditModalParams {
  resourceType: 'canvas' | 'folder';
  resourceId: string;
  resourceTitle?: string;
  folderId?: string | null;
  folderName?: string | null;
  ownerName?: string | null;
  onSuccess?: (result: {
    requestId: string;
    scope: 'canvas' | 'folder';
    alreadyCanEdit?: boolean;
  }) => void;
}

interface RequestEditModalStoreState {
  target: RequestEditModalParams | null;
  openRequestEditModal: (params: RequestEditModalParams) => void;
  closeRequestEditModal: () => void;
}

export const useRequestEditModalStore = getOrCreateDevSingleton('useRequestEditModalStore', () =>
  create<RequestEditModalStoreState>()((set) => ({
    target: null,
    openRequestEditModal: (params) => set({ target: params }),
    closeRequestEditModal: () => set({ target: null }),
  })),
);
