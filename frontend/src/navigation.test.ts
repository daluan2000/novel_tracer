import { describe, expect, it } from 'vitest'
import { graphSections, parseRoute, routeHash } from './navigation'
describe('workspace navigation', () => {
  it.each(graphSections)('restores the $label subpage directly', ({ id }) => {
    expect(parseRoute(`#/graph/${id}`)).toEqual({ page: 'graph', graphSection: id })
    expect(routeHash({ page: 'graph', graphSection: id })).toBe(`#/graph/${id}`)
  })
  it('opens the default workspace for incomplete or unknown routes', () => {
    expect(routeHash(parseRoute('#/graph'))).toBe('#/agent')
    expect(routeHash(parseRoute('#/graph/unknown'))).toBe('#/agent')
    expect(parseRoute('#/unknown').page).toBe('agent')
  })
})
