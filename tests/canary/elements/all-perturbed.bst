# Pass 3 builds this: all.bst with c.bst replaced by c2.bst. Only c2.bst and
# this stack may build; a.bst and b.bst must come from the cache.
kind: stack
depends:
- a.bst
- b.bst
- c2.bst
