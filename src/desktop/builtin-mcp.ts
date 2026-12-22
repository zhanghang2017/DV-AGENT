export interface BuiltinMcpToolDefinition {
  name: string;
  description?: string;
  inputSchema: Record<string, unknown>;
  annotations?: Record<string, unknown>;
}

export type BuiltinMcpStatus = 'idle' | 'connecting' | 'ready' | 'error' | 'disposed';

export type BuiltinMcpSyncStatus = 'idle' | 'synced' | 'sync_failed';

export interface BuiltinMcpStatusSnapshot {
  id: string;
  name: string;
  version: string;
  status: BuiltinMcpStatus;
  toolCount: number;
  lastError?: string;
  syncStatus: BuiltinMcpSyncStatus;
  syncedToolCount?: number;
  lastSyncError?: string;
}

/**
 * Unified contract for product-managed builtin MCP servers hosted inside DesktopHost.
 * Future builtin MCP services implement this interface and register with BuiltinMcpRegistry
 * without duplicating dispatch, lifecycle, or status plumbing.
 */
export interface BuiltinMcpService<TContext = unknown> {
  readonly id: string;
  readonly name: string;
  readonly version: string;
  readonly status: BuiltinMcpStatus;
  readonly lastError?: string;
  connect(): Promise<void>;
  listTools(): Promise<BuiltinMcpToolDefinition[]>;
  reconnect?(): Promise<BuiltinMcpToolDefinition[]>;
  call(
    context: TContext,
    name: string,
    args: Record<string, unknown>,
    signal: AbortSignal,
    options?: unknown,
  ): Promise<unknown>;
  release(runId: string): Promise<void>;
  dispose(): Promise<void>;
}

/**
 * Registry and lifecycle manager for all Host-hosted builtin MCP services.
 * External user-configured MCP servers continue to use MCPManager with separate
 * credentials and resources.
 */
export class BuiltinMcpRegistry {
  private readonly services = new Map<string, BuiltinMcpService<any>>();
  private readonly toolCounts = new Map<string, number>();
  private readonly syncStates = new Map<string, { status: BuiltinMcpSyncStatus; syncedToolCount?: number; lastSyncError?: string }>();
  private readonly listeners = new Set<(id: string, tools: BuiltinMcpToolDefinition[]) => void | Promise<void>>();

  register<TContext>(service: BuiltinMcpService<TContext>): void {
    this.services.set(service.id, service);
  }

  unregister(id: string): void {
    this.services.delete(id);
    this.toolCounts.delete(id);
    this.syncStates.delete(id);
  }

  get<TContext = unknown>(id: string): BuiltinMcpService<TContext> | undefined {
    return this.services.get(id) as BuiltinMcpService<TContext> | undefined;
  }

  list(): BuiltinMcpService<any>[] {
    return [...this.services.values()];
  }

  onToolsUpdated(listener: (id: string, tools: BuiltinMcpToolDefinition[]) => void | Promise<void>): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  async connect(id: string): Promise<void> {
    const service = this.services.get(id);
    if (!service) {
      throw new Error(`未注册内置 MCP 服务: ${id}`);
    }
    await service.connect();
  }

  async listTools(id: string): Promise<BuiltinMcpToolDefinition[]> {
    const service = this.services.get(id);
    if (!service) {
      throw new Error(`未注册内置 MCP 服务: ${id}`);
    }
    const tools = await service.listTools();
    this.toolCounts.set(id, tools.length);
    return tools;
  }

  async callTool<TContext = unknown>(
    id: string,
    context: TContext,
    name: string,
    args: Record<string, unknown>,
    signal: AbortSignal,
    options?: unknown,
  ): Promise<unknown> {
    const service = this.services.get(id);
    if (!service) {
      throw new Error(`未注册内置 MCP 服务: ${id}`);
    }
    return service.call(context, name, args, signal, options);
  }

  markSynced(id: string, syncedToolCount: number): void {
    this.syncStates.set(id, { status: 'synced', syncedToolCount });
  }

  markSyncFailed(id: string, error: unknown): void {
    const message = error instanceof Error ? error.message : String(error ?? '工具目录同步失败');
    const prev = this.syncStates.get(id);
    this.syncStates.set(id, {
      status: 'sync_failed',
      ...(prev?.syncedToolCount !== undefined ? { syncedToolCount: prev.syncedToolCount } : {}),
      lastSyncError: message,
    });
  }

  async reconnect(id: string): Promise<BuiltinMcpToolDefinition[]> {
    const service = this.services.get(id);
    if (!service) {
      throw new Error(`未注册内置 MCP 服务: ${id}`);
    }
    const tools = service.reconnect ? await service.reconnect() : await service.listTools();
    this.toolCounts.set(id, tools.length);
    for (const listener of this.listeners) {
      try {
        await Promise.resolve(listener(id, tools));
      } catch (error) {
        this.markSyncFailed(id, error);
      }
    }
    return tools;
  }

  private buildSnapshot(service: BuiltinMcpService<any>): BuiltinMcpStatusSnapshot {
    const sync = this.syncStates.get(service.id);
    return {
      id: service.id,
      name: service.name,
      version: service.version,
      status: service.status,
      toolCount: this.toolCounts.get(service.id) ?? 0,
      ...(service.lastError ? { lastError: service.lastError } : {}),
      syncStatus: sync?.status ?? 'idle',
      ...(sync?.syncedToolCount !== undefined ? { syncedToolCount: sync.syncedToolCount } : {}),
      ...(sync?.lastSyncError ? { lastSyncError: sync.lastSyncError } : {}),
    };
  }

  getStatus(id?: string): BuiltinMcpStatusSnapshot | BuiltinMcpStatusSnapshot[] | undefined {
    if (typeof id === 'string' && id) {
      const service = this.services.get(id);
      if (!service) return undefined;
      return this.buildSnapshot(service);
    }
    return this.statusSnapshot();
  }

  statusSnapshot(): BuiltinMcpStatusSnapshot[] {
    return [...this.services.values()].map((service) => this.buildSnapshot(service));
  }

  async releaseRun(runId: string): Promise<void> {
    await Promise.all([...this.services.values()].map((s) => s.release(runId).catch(() => {})));
  }

  async dispose(): Promise<void> {
    await Promise.all([...this.services.values()].map((s) => s.dispose().catch(() => {})));
  }
}
