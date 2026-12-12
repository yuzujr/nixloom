/**
 * Host half of the dsh-session-delete bundle.
 *
 * One Remote method, `sessionDelete/deleteSession`, permanently deletes a
 * conversation session: it stops any running work, drops every durable
 * workspace-registry reference (archive set, pin set, workspace accounting),
 * and removes the session's on-disk directory under the sessions root plus
 * its projection-cache record. The shipped archive feature only hides a
 * session; this is the true removal path.
 */
import { join } from "node:path";
import { readdir, rm, stat } from "node:fs/promises";
import { Remote, RemoteError, TypertRemoteService } from "@deepseek-ai/dsh-typert-protocol";
import { dshHomePath } from "@deepseek-ai/dsh-home-paths";

/**
 * Encode one string as a single safe path segment, mirroring the session
 * persistence layout so the deleted directory is exactly the one the JSONL
 * backend owns. Safe code units stay literal; everything else becomes `~XXXX`.
 * @param raw - non-empty string to encode.
 * @returns the escaped single path segment.
 */
function encodeSegment(raw) {
	if (raw.length === 0) throw new Error("cannot encode an empty path segment");
	if (raw === ".") return "~002E";
	if (raw === "..") return "~002E~002E";
	let out = "";
	for (let i = 0; i < raw.length; i += 1) {
		const code = raw.charCodeAt(i);
		const ch = String.fromCharCode(code);
		if (ch !== "~" && /^[A-Za-z0-9._-]$/.test(ch)) out += ch;
		else out += `~${code.toString(16).toUpperCase().padStart(4, "0")}`;
	}
	return out;
}

/**
 * Build the readable project directory key for a session's cwd, mirroring
 * `@deepseek-ai/dsh-session-persistence-jsonl`'s lossy separator convention.
 * @param cwd - absolute project directory path.
 * @returns one filesystem-safe directory name.
 */
function projectKey(cwd) {
	let readable = "";
	let separatorRun = false;
	for (let i = 0; i < cwd.length; i += 1) {
		const code = cwd.charCodeAt(i);
		const ch = String.fromCharCode(code);
		if (ch === "/" || ch === "\\" || ch === ":") {
			if (!separatorRun) readable += "-";
			separatorRun = true;
		} else if (ch !== "~" && /^[A-Za-z0-9._-]$/.test(ch)) {
			readable += ch;
			separatorRun = false;
		} else {
			readable += `~${code.toString(16).toUpperCase().padStart(4, "0")}`;
			separatorRun = false;
		}
	}
	return `--${(readable.replace(/^-+/, "") || "root").slice(0, 251)}--`;
}

/** Remote service that permanently deletes conversation sessions. */
export class SessionDeleteController extends TypertRemoteService {
	static inject = ["workspaceRegistry"];

	constructor(ctx) {
		super(ctx, "sessionDelete");
	}

	/**
	 * Permanently delete one session. Running work is stopped first so no
	 * provider can write after the logs are gone; every durable registry
	 * reference is dropped before the disk artifacts are removed. The call is
	 * idempotent at the tail: a session whose directory is already gone still
	 * resolves with `removedFromDisk: false`.
	 * @param sessionId - the session to delete.
	 * @returns `{ deleted, sessionId, removedFromDisk }` after removal.
	 */
	async deleteSession(sessionId) {
		if (typeof sessionId !== "string" || sessionId.length === 0) {
			throw new RemoteError("session-delete/invalid-session", "session-delete: sessionId must be a non-empty string");
		}
		const registry = this.ctx.get("workspaceRegistry");
		if (registry === undefined || registry === null) {
			throw new RemoteError("session-delete/unavailable", "session-delete: the workspace registry service is unavailable");
		}
		if (!(await registry.sessionKnown(sessionId))) {
			throw new RemoteError("session-delete/not-found", `session-delete: session '${sessionId}' is unknown`);
		}
		await registry.stopSessionActivity(sessionId);
		const hadLiveSession = this.disposeLiveSession(sessionId);
		if (registry.archivedSessionIds.includes(sessionId)) await registry.unarchiveSession(sessionId);
		if (registry.pinnedSessionIds.includes(sessionId)) await registry.unpinSession(sessionId);
		for (const workspace of registry.list()) {
			if (workspace.sessionIds.includes(sessionId)) await workspace.detachSession(sessionId);
		}
		const removedFromDisk = await this.removeArtifacts(sessionId);
		if (!hadLiveSession) {
			this.ctx.emit("api-session/removed", sessionId);
		}
		return { deleted: true, sessionId, removedFromDisk };
	}

	/**
	 * Detach a live in-memory session (and its agent if present) before disk
	 * removal so persistence writers and projection caches flush and close
	 * cleanly instead of recreating deleted files.
	 * @param sessionId - the session to detach from live registries.
	 * @returns whether a live session was detached (which already emits `api-session/removed`).
	 */
	disposeLiveSession(sessionId) {
		const agents = this.ctx.get("agents");
		const agentEntry = agents?.store?.get?.(sessionId);
		if (typeof agentEntry?.detach === "function") {
			try {
				agentEntry.detach();
			} catch {
				/* best-effort agent detach */
			}
		}
		const sessions = this.ctx.get("sessions");
		const sessionEntry = sessions?.store?.get?.(sessionId);
		if (typeof sessionEntry?.detach === "function") {
			try {
				sessionEntry.detach();
				return true;
			} catch {
				/* fall through to explicit api-session/removed emit */
			}
		}
		return false;
	}

	/**
	 * Remove the session's on-disk directory and projection-cache record.
	 * The directory is located through the live header's cwd when available
	 * and by scanning every project directory under the sessions root, so a
	 * stale or missing header never strands the logs.
	 * @param sessionId - the session whose artifacts are removed.
	 * @returns whether a session directory was actually removed.
	 */
	async removeArtifacts(sessionId) {
		const encoded = encodeSegment(sessionId);
		const root = dshHomePath("sessions");
		const candidates = [];
		const live = this.ctx.get("sessions")?.get(sessionId);
		const cwd = live?.header?.cwd;
		if (typeof cwd === "string" && cwd.length > 0) {
			candidates.push(join(root, projectKey(cwd), encoded));
		}
		try {
			for (const entry of await readdir(root, { withFileTypes: true })) {
				if (!entry.isDirectory()) continue;
				candidates.push(join(root, entry.name, encoded));
			}
		} catch {
			/* a missing sessions root means there is nothing to remove */
		}
		let removedFromDisk = false;
		for (const dir of new Set(candidates)) {
			try {
				await stat(dir);
			} catch {
				continue;
			}
			await rm(dir, { recursive: true, force: true });
			removedFromDisk = true;
		}
		const cache = join(dshHomePath("storages"), "session_projcache", "sessions", `${sessionId}.json`);
		try {
			await rm(cache, { force: true });
		} catch {
			/* the projection cache is best-effort */
		}
		return removedFromDisk;
	}
}

export default SessionDeleteController;

/**
 * Mark `deleteSession` as a Remote method without a build step. This is the
 * plain-JavaScript form of the compiled `@Remote("deleteSession")` decorator:
 * the initializer runs against an object whose prototype is the service class,
 * which attaches the source marker the Gateway's SRC discovery reads.
 */
Remote("deleteSession")(undefined, {
	private: false,
	static: false,
	name: "deleteSession",
	addInitializer(fn) {
		fn.call(Object.create(SessionDeleteController.prototype));
	},
});
