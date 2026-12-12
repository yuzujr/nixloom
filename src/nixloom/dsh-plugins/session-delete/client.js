/**
 * Client half of the dsh-session-delete bundle: a "Delete session" entry in
 * the conversation context menu plus one confirmation dialog. Confirming calls
 * the host's `sessionDelete/deleteSession` Remote method, which stops the
 * session's work and permanently removes its logs.
 */
window.__ModuleLoader__.load({
	id: "dsh-session-delete",
	factory(require) {
		const React = require("react");
		const { jsx, jsxs, Fragment } = require("react/jsx-runtime");
		const z = require("zod");
		const primitives = require("@deepseek-ai/dsh-client-ui-primitives");

		//#region inlined RemoteInfo (from @deepseek-ai/dsh-typert-protocol/remote-info)
		function createTypertRemoteInfo(spec, zod) {
			return new RemoteInfo(spec, zod);
		}
		class RemoteInfo {
			spec;
			zod;
			index;
			constructor(spec, zod) {
				this.spec = spec;
				this.zod = zod;
			}
			get package() { return this.spec.package; }
			get descriptors() { return this.resolve().descriptors; }
			get methods() { return this.resolve().methods; }
			resolve() {
				if (this.index !== undefined) return this.index;
				const zod = this.zod;
				const descriptors = [];
				const methods = Object.create(null);
				for (const [endpoint, definition] of Object.entries(this.spec.methods)) {
					const separator = endpoint.indexOf("/");
					const namespace = endpoint.slice(0, separator);
					const method = endpoint.slice(separator + 1);
					const parameters = definition.parameters.map((parameter) => ({ ...parameter, wire: parameter.wire ?? parameter.name }));
					const descriptor = {
						...definition,
						id: `${this.spec.package}#${endpoint}`,
						namespace,
						method,
						parameters,
						result: definition.result,
					};
					if (definition.invocation.kind === "direct") {
						const inputs = [];
						Object.assign(descriptor, {
							input(options) {
								const strict = options?.strict === true;
								return inputs[strict ? 1 : 0] ??= new NamedInput(parameters, strict, zod);
							},
							invoke(remote, input, signal) {
								const named = input;
								const values = parameters.map((parameter) => named[parameter.wire]);
								if (definition.cancellation !== undefined) values.push(signal);
								const receiver = Reflect.get(remote, namespace);
								const call = Reflect.get(receiver, method);
								return call.apply(receiver, values);
							},
						});
						methods[endpoint] = descriptor;
					}
					descriptors.push(descriptor);
				}
				return (this.index = { descriptors, methods });
			}
		}
		function optional(parameter) {
			return parameter.source === "json" && parameter.acceptsUndefined === true;
		}
		class NamedInput {
			parameters;
			strict;
			zod;
			schema;
			projection;
			constructor(parameters, strict, zod) {
				this.parameters = parameters;
				this.strict = strict;
				this.zod = zod;
			}
			codec(parameter) {
				return this.strict ? parameter.strictCodec : parameter.codec;
			}
			create = () => (this.schema ??= this.zod.strictObject(Object.fromEntries(this.parameters.map((parameter) => {
				const value = this.codec(parameter).create();
				return [parameter.wire, optional(parameter) ? value.optional() : value.nonoptional()];
			}))));
			get jsonSchema() { return this.project().jsonSchema; }
			get jsonSchemaError() { return this.project().jsonSchemaError; }
			project() {
				if (this.projection !== undefined) return this.projection;
				const unavailable = this.parameters.find((parameter) => this.codec(parameter).jsonSchema === undefined);
				if (unavailable !== undefined) {
					return (this.projection = { jsonSchemaError: this.codec(unavailable).jsonSchemaError ?? `No JSON Schema for parameter ${unavailable.wire}` });
				}
				return (this.projection = {
					jsonSchema: {
						type: "object",
						properties: Object.fromEntries(this.parameters.map((parameter) => [parameter.wire, {
							...this.codec(parameter).jsonSchema,
							...(parameter.description === undefined ? {} : { description: parameter.description }),
						}])),
						required: this.parameters.filter((parameter) => !optional(parameter)).map((parameter) => parameter.wire),
						additionalProperties: false,
					},
				});
			}
		}
		//#endregion

		const NS = "session-delete";

		/** Simplified Chinese dictionary (the key-set source of truth). */
		const zh = {
			"menu.deleteSession": "删除会话",
			"confirm.title": "删除会话？",
			"confirm.desc": "“{title}”及其全部聊天记录将被永久删除。正在运行的工作会先停止；此操作无法撤销。",
			"confirm.action": "删除",
			"confirm.pending": "正在删除…",
			"cancel": "取消",
			"close": "关闭",
		};

		/** English dictionary, checked complete against the zh key set. */
		const en = {
			"menu.deleteSession": "Delete session",
			"confirm.title": "Delete this session?",
			"confirm.desc": "\u201C{title}\u201D and its entire conversation history will be permanently deleted. Running work stops first; this cannot be undone.",
			"confirm.action": "Delete",
			"confirm.pending": "Deleting\u2026",
			"cancel": "Cancel",
			"close": "Close",
		};

		//#region confirmation request store
		const listeners = new Set();
		let pending = null;
		function emit() {
			for (const listener of [...listeners]) listener();
		}
		const confirmStore = {
			subscribe(listener) {
				listeners.add(listener);
				return () => listeners.delete(listener);
			},
			getSnapshot() {
				return pending;
			},
			open(sessionId, displayTitle) {
				pending = { sessionId, displayTitle };
				emit();
			},
			close() {
				pending = null;
				emit();
			},
		};
		//#endregion

		const TYPERT_REMOTE = createTypertRemoteInfo({
			package: "dsh-session-delete",
			methods: {
				"sessionDelete/deleteSession": {
					service: "sessionDelete",
					description: "Permanently delete one conversation session: stops its running work, removes every workspace-registry reference, and deletes its on-disk logs and projection cache.",
					invocation: { kind: "direct" },
					parameters: [
						{
							name: "sessionId",
							description: "the session to delete permanently",
							source: "json",
							codec: {
								mode: "strict",
								typeSymbol: "@deepseek-ai/dsh-session/types#SessionId",
								create: () => z.string(),
								jsonSchema: { type: "string" },
							},
							strictCodec: {
								mode: "strict",
								typeSymbol: "@deepseek-ai/dsh-session/types#SessionId",
								create: () => z.string(),
								jsonSchema: { type: "string" },
							},
						},
					],
					result: {
						mode: "strict",
						typeSymbol: "dsh-session-delete#DeleteSessionResult",
						create: () => z.object({
							deleted: z.boolean(),
							sessionId: z.string(),
							removedFromDisk: z.boolean(),
						}),
					},
				},
			},
		}, z);

		const inject = ["contextMenus", "slots", "locale", "remote"];

		/** One request's dialog: in-flight and error state die with it. */
		function DeleteConfirmForm({ request, deleteSession, t }) {
			const [busy, setBusy] = React.useState(false);
			const [error, setError] = React.useState(null);
			const close = () => {
				if (busy) return;
				confirmStore.close();
			};
			const confirm = async () => {
				setBusy(true);
				setError(null);
				try {
					const result = await deleteSession(request.sessionId);
					if (result !== null && typeof result === "object" && result.ok === false) {
						throw new Error(result.error?.message ?? "session-delete: the request failed");
					}
					confirmStore.close();
				} catch (reason) {
					setBusy(false);
					setError(reason instanceof Error ? reason.message : String(reason));
				}
			};
			return jsx(primitives.Modal, {
				open: true,
				onClose: close,
				closeLabel: t("close"),
				title: t("confirm.title"),
				description: t("confirm.desc", { title: request.displayTitle || request.sessionId }),
				footer: jsxs(Fragment, {
					children: [
						jsx(primitives.Button, {
							variant: "outline",
							disabled: busy,
							onClick: close,
							children: t("cancel"),
						}),
						jsx(primitives.Button, {
							variant: "primary",
							autoFocus: true,
							disabled: busy,
							onClick: confirm,
							children: busy ? t("confirm.pending") : t("confirm.action"),
						}),
					],
				}),
				children: error === null ? null : jsx("div", {
					role: "alert",
					style: { color: "var(--dsw-alias-state-error-primary)", fontSize: 13, lineHeight: "20px" },
					children: error,
				}),
			});
		}

		/** The `shell.overlay` entry: nothing while no deletion is pending. */
		function DeleteSessionConfirmDialog({ deleteSession, t }) {
			const request = React.useSyncExternalStore(confirmStore.subscribe, confirmStore.getSnapshot);
			if (request === null) return null;
			return jsx(DeleteConfirmForm, { request, deleteSession, t }, request.sessionId);
		}

		/**
		 * Mount the Remote contribution, register the context-menu entry and
		 * the confirmation dialog.
		 * @param ctx - client plugin context.
		 * @returns disposer for every contribution.
		 */
		async function apply(ctx) {
			ctx.effect(() => ctx.locale.register(NS, { zh, en }), "session-delete: dictionaries");

			const unmount = await ctx.remote.$mount(TYPERT_REMOTE);
			const ui = ctx.inject(["remote.sessionDelete"], (inner) => {
				const t = inner.locale.bind(NS);
				inner.effect(() => inner.contextMenus.register({
					id: "session.delete",
					target: "session",
					order: 700,
					observe: () => [inner.locale],
					resolve: (target) => [{
						id: "delete",
						label: t("menu.deleteSession"),
						icon: { key: "workspace.delete" },
						separatorBefore: true,
						danger: true,
						run: () => confirmStore.open(target.sessionId, target.displayTitle ?? ""),
					}],
				}), "session-delete: menu");

				inner.slots.inject("shell.overlay", function* () {
					yield inner.slots.register({
						name: "shell.overlay",
						id: "session-delete.confirm",
						locale: NS,
						inject: () => ({
							deleteSession: (sessionId) => inner.remote.sessionDelete.deleteSession(sessionId),
						}),
					}, DeleteSessionConfirmDialog);
				});
			});
			try {
				await ui;
			} catch (error) {
				await ui.dispose();
				await unmount();
				throw error;
			}

			return async () => {
				await ui.dispose();
				await unmount();
			};
		}

		return { apply, inject };
	},
});
