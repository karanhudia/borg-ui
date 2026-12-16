type AgentNameFields = { name?: string | null; hostname?: string | null }

/**
 * The name an operator chose at enrollment is the agent's identity (provisioning
 * looks agents up by it); the hostname is only what the machine reported.
 */
export function agentDisplayName(agent: AgentNameFields | null | undefined): string {
  return agent?.name || agent?.hostname || ''
}

/** The hostname, when it says something the display name does not. */
export function agentHostnameDetail(agent: AgentNameFields | null | undefined): string | undefined {
  return agent?.name && agent.hostname && agent.hostname !== agent.name ? agent.hostname : undefined
}
