// Authorization for tool calls through the gateway. Cedar denies by default: a call is
// allowed only if a permit matches and no forbid does. The same file is meant to be
// loaded by AgentCore Policy on AWS.

// Investigators may call every read-only tool.
@id("investigators-read")
permit (principal in Role::"investigator", action in Action::"read", resource);

// Investigators may preview any write: a dry run changes nothing.
@id("investigators-preview-writes")
permit (principal in Role::"investigator", action in Action::"write", resource)
when { context.dry_run };

// Executing a write needs a human approval bound to exactly this call (tool + arguments),
// verified by the gateway before this policy is evaluated.
@id("executors-approved-writes")
permit (principal in Role::"executor", action in Action::"write", resource)
when { !context.dry_run && context.approval_valid };

// Hard ceiling on scale-out, whatever an approval says.
@id("scale-ceiling")
forbid (principal, action == Action::"scale_deployment", resource)
when { context has replicas && context.replicas > 5 };
