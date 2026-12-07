/**
 * Remote Workspace Hooks - Custom hooks for remote machine, API key, and session management
 */

import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { remoteApi } from '@/api';
import type { StoreApiKeyRequest, UpdateApiKeyRequest, CreateRemoteSessionRequest } from '@/api';
import { generateUUID } from '@/utils/uuid';

// ==================== Machine Hooks ====================

export function useMachines(tenantId?: number) {
  return useQuery({
    queryKey: tenantId !== undefined ? ['remote', 'machines', tenantId] : ['remote', 'machines'],
    queryFn: () => remoteApi.listMachines(tenantId),
    refetchInterval: 30000, // 每 30 秒自动刷新，匹配心跳更新频率
  });
}

export function useMachineUsers(machineId: string | null) {
  return useQuery({
    queryKey: ['remote', 'machines', machineId, 'users'],
    queryFn: () => remoteApi.getMachineUsers(machineId ?? ''),
    enabled: !!machineId,
  });
}

export function useMachineSessions(
  machineId: string | null,
  options?: { status?: string; limit?: number }
) {
  return useQuery({
    queryKey: ['remote', 'machines', machineId, 'sessions', options],
    queryFn: () => remoteApi.getMachineSessions(machineId ?? '', options),
    enabled: !!machineId,
    refetchInterval: 30000, // 30s refresh to match heartbeat frequency
  });
}

export function useGenerateToken() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (tenantId?: number) => remoteApi.generateRegistrationToken(tenantId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['remote', 'machines'] });
    },
  });
}

export function useDeregisterMachine() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (machineId: string) => remoteApi.deregisterMachine(machineId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['remote', 'machines'] });
      queryClient.invalidateQueries({ queryKey: ['remote', 'available-machines'] });
    },
  });
}

export function useRotateMachineToken() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (machineId: string) => remoteApi.rotateMachineToken(machineId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['remote', 'machines'] });
    },
  });
}

export function useRevokeMachineToken() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (machineId: string) => remoteApi.revokeMachineToken(machineId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['remote', 'machines'] });
    },
  });
}

export function useAssignUser() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      machineId,
      userId,
      permission,
    }: {
      machineId: string;
      userId: number;
      permission?: string;
    }) => remoteApi.assignUser(machineId, userId, permission),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({
        queryKey: ['remote', 'machines', variables.machineId, 'users'],
      });
      queryClient.invalidateQueries({ queryKey: ['remote', 'machines'] });
      queryClient.invalidateQueries({ queryKey: ['remote', 'available-machines'] });
    },
  });
}

export function useRevokeUser() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ machineId, userId }: { machineId: string; userId: number }) =>
      remoteApi.revokeUser(machineId, userId),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({
        queryKey: ['remote', 'machines', variables.machineId, 'users'],
      });
      queryClient.invalidateQueries({ queryKey: ['remote', 'machines'] });
      queryClient.invalidateQueries({ queryKey: ['remote', 'available-machines'] });
    },
  });
}

// ==================== API Key Hooks ====================

export function useApiKeys(tenantId?: number) {
  return useQuery({
    queryKey: ['api-keys', tenantId],
    queryFn: () => remoteApi.listApiKeys(tenantId),
  });
}

export function useStoreApiKey() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: StoreApiKeyRequest) => remoteApi.storeApiKey(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['api-keys'] });
    },
  });
}

export function useDeleteApiKey() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ keyId, tenantId }: { keyId: number; tenantId?: number }) =>
      remoteApi.deleteApiKey(keyId, tenantId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['api-keys'] });
    },
  });
}

export function useUpdateApiKey() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: UpdateApiKeyRequest) => remoteApi.updateApiKey(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['api-keys'] });
    },
  });
}

export function useFetchApiKeyModels() {
  return useMutation({
    mutationFn: ({
      keyId,
      tenantId,
      inline,
    }: {
      keyId: number | null;
      tenantId?: number;
      inline?: { apiKey?: string; baseUrl?: string; provider?: string };
    }) => remoteApi.fetchApiKeyModels(keyId, tenantId, inline),
  });
}

// ==================== Available Machines Hooks ====================

export function useAvailableMachines() {
  return useQuery({
    queryKey: ['remote', 'available-machines'],
    queryFn: () => remoteApi.getAvailableMachines(),
  });
}

// ==================== Session Hooks ====================

export function useCreateRemoteSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: CreateRemoteSessionRequest) => {
      // Issue #3206: Generate idempotency key for deduplication
      // Issue #3364: Use generateUUID for browser compatibility
      const idempotencyKey = generateUUID();
      return remoteApi.createSession(data, idempotencyKey);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['sessions'] });
    },
  });
}

export function useRemoteSession(sessionId: string | null) {
  return useQuery({
    queryKey: ['remote', 'sessions', sessionId],
    queryFn: () => remoteApi.getSession(sessionId ?? ''),
    enabled: !!sessionId,
    refetchInterval: (query) => {
      const data = query.state.data;
      // Paused sessions don't need frequent polling
      if (data && (data as Record<string, unknown>).status === 'paused') return 30000;
      return sessionId ? 3000 : false;
    },
  });
}

export function useSendMessage() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ sessionId, content }: { sessionId: string; content: string }) =>
      remoteApi.sendMessage(sessionId, content),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({ queryKey: ['remote', 'sessions', variables.sessionId] });
    },
  });
}

export function useStopRemoteSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (sessionId: string) => remoteApi.stopSession(sessionId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['sessions'] });
    },
  });
}

export function usePauseRemoteSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (sessionId: string) => remoteApi.pauseSession(sessionId),
    onMutate: async (sessionId) => {
      await queryClient.cancelQueries({ queryKey: ['remote', 'sessions', sessionId] });
      const previous = queryClient.getQueryData(['remote', 'sessions', sessionId]);
      queryClient.setQueryData(['remote', 'sessions', sessionId], (old: unknown) =>
        old ? { ...old, status: 'paused' } : old
      );
      return { previous, sessionId };
    },
    onError: (_err, sessionId, context) => {
      if (context?.previous) {
        queryClient.setQueryData(['remote', 'sessions', sessionId], context.previous);
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['sessions'] });
    },
  });
}

export function useResumeRemoteSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (sessionId: string) => remoteApi.resumeSession(sessionId),
    onMutate: async (sessionId) => {
      await queryClient.cancelQueries({ queryKey: ['remote', 'sessions', sessionId] });
      const previous = queryClient.getQueryData(['remote', 'sessions', sessionId]);
      queryClient.setQueryData(['remote', 'sessions', sessionId], (old: unknown) =>
        old ? { ...old, status: 'active' } : old
      );
      return { previous, sessionId };
    },
    onError: (_err, sessionId, context) => {
      if (context?.previous) {
        queryClient.setQueryData(['remote', 'sessions', sessionId], context.previous);
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['sessions'] });
    },
  });
}

// ==================== Run Timeline Hooks ====================
// These back the persisted provenance timeline. The API returns
// { disabled: true } when the backend feature flag is off; callers should
// treat that as "render nothing" rather than an error.

export function useRunEvents(sessionId: string | null) {
  return useQuery({
    queryKey: ['remote', 'run-timeline', sessionId],
    queryFn: () => remoteApi.getRunEvents(sessionId ?? ''),
    enabled: !!sessionId,
    // Poll while a session is live so the timeline streams new events.
    refetchInterval: (query) => {
      const data = query.state.data as { disabled?: boolean } | undefined;
      if (data?.disabled) return false;
      const run = (data as { run?: { status?: string } } | undefined)?.run;
      const terminal = run && ['completed', 'stopped', 'error'].includes(run.status ?? '');
      return terminal ? false : 5000;
    },
  });
}

export function useRunApprovals(sessionId: string | null) {
  return useQuery({
    queryKey: ['remote', 'run-timeline', sessionId, 'approvals'],
    queryFn: () => remoteApi.getRunApprovals(sessionId ?? ''),
    enabled: !!sessionId,
    refetchInterval: (query) => {
      const data = query.state.data as { disabled?: boolean } | undefined;
      return data?.disabled ? false : 10000;
    },
  });
}

// ==================== External Issuer Hooks (Issue #3500) ====================

export function useExternalIssuers() {
  return useQuery({
    queryKey: ['external-issuers'],
    queryFn: () => remoteApi.listExternalIssuers(),
  });
}

export function useExternalIssuer(issuerPk: number) {
  return useQuery({
    queryKey: ['external-issuers', issuerPk],
    queryFn: () => remoteApi.getExternalIssuer(issuerPk),
    enabled: !!issuerPk,
  });
}

export function useCreateExternalIssuer() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: import('@/api').CreateExternalIssuerRequest) =>
      remoteApi.createExternalIssuer(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['external-issuers'] });
    },
  });
}

export function useUpdateExternalIssuer() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      issuerPk,
      data,
    }: {
      issuerPk: number;
      data: import('@/api').UpdateExternalIssuerRequest;
    }) => remoteApi.updateExternalIssuer(issuerPk, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['external-issuers'] });
    },
  });
}

export function useDeleteExternalIssuer() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (issuerPk: number) => remoteApi.deleteExternalIssuer(issuerPk),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['external-issuers'] });
      queryClient.invalidateQueries({ queryKey: ['external-identity-mappings'] });
    },
  });
}

export function useUpdateExternalIssuerModels() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ issuerPk, allowedModels }: { issuerPk: number; allowedModels: string[] }) =>
      remoteApi.updateExternalIssuerModels(issuerPk, allowedModels),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['external-issuers'] });
    },
  });
}

export function useExternalIdentityMappings(issuerId?: string) {
  return useQuery({
    queryKey: ['external-identity-mappings', issuerId],
    queryFn: () => remoteApi.listExternalIdentityMappings(issuerId),
    enabled: !!issuerId,
  });
}

export function useCreateExternalIdentityMapping() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: import('@/api').CreateExternalIdentityMappingRequest) =>
      remoteApi.createExternalIdentityMapping(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['external-identity-mappings'] });
    },
  });
}

export function useDeleteExternalIdentityMapping() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (mappingId: number) => remoteApi.deleteExternalIdentityMapping(mappingId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['external-identity-mappings'] });
    },
  });
}
