// MEMBERSHIP. The one rule deciding whether a task or a note belongs to a
// scope: it carries at least one of the scope's tags. Every view that
// narrows to the focus (/tasks, /notes, /garden, the graph, advisory) goes
// through this or through `scopeTagIds` sent to the
// server's `any_tag_ids`, which applies the same rule to the same set.
//
// Before task c57f6ed7 there were five copies and they disagreed: /tasks
// and the graph matched the client's PROJECT tags only, so an item tagged
// with the client and no project vanished under a client focus, while
// /notes and /garden kept it. Measured on the code, not reported: the two
// families differed exactly by the client tag. The rule kept is the wider
// one (client tag plus its projects under a client focus, the project tag
// alone under a project focus), so a task and a note with the same tags are
// in or out together.
export function carriesAny(
  tags: readonly { id: string }[] | null | undefined,
  scope: readonly string[],
): boolean {
  return (tags ?? []).some((g) => scope.includes(g.id))
}
