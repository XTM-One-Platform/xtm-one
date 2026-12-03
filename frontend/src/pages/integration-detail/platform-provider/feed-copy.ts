/**
 * The words a console uses for the platform LLM provider its integration
 * feeds: which provider, and which credential the provider runs on. Each
 * console declares one table of catalog keys, tagged for the i18n check, so the shared
 * cards and the feed hook translate them.
 */
export interface FeedCopy {
  /** The provider's name, shown when the config has no display name of its own. */
  label: string;
  /** Under "Platform LLM provider" on the Models tab. */
  description: string;
  /** Under "Platform LLM provider" on the Overview. */
  overviewDescription: string;
  /** Says the config's credential follows the integration's. */
  follows: string;
  /** What creating the provider does, before there is one. */
  createHint: string;
  /** What adopting an existing config does. */
  adoptHint: string;
  /** The picker of the configs it may adopt. */
  pickProvider: string;
  /** The confirmation before adopting one. */
  adoptConfirm: string;
  /** The confirmation before unlinking. */
  unlinkConfirm: string;
  /** The toast once the provider is created. */
  created: string;
}
