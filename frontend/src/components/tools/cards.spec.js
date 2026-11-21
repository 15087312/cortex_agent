import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import TerminalCard from './TerminalCard.vue'
import DiffCard from './DiffCard.vue'
import ReadCard from './ReadCard.vue'
import SearchCard from './SearchCard.vue'
import WebCard from './WebCard.vue'
import GenericCard from './GenericCard.vue'

describe('工具子卡片最小契约', () => {
  it('TerminalCard：exit code 与空输出状态', () => {
    const w = mount(TerminalCard, { props: { view: { title: 'pytest', cwd: '/repo', exit_code: 1, output: '' }, status: 'error' } })
    expect(w.text()).toContain('pytest')
    expect(w.text()).toContain('/repo')
    expect(w.find('.tool-card-badge.error').exists()).toBe(true)
    expect(w.find('.tool-card-empty').exists()).toBe(true)
  })

  it('DiffCard：diff-file 行与 +N/-M', () => {
    const w = mount(DiffCard, { props: { view: {
      title: 'x.py', action: 'updated', additions: 1, deletions: 1,
      diffs: [{ path: 'x.py', lines: ['+++ x.py', '-old', '+new'] }],
    } } })
    expect(w.find('.diff-line.diff-file').exists()).toBe(true)
    expect(w.find('.diff-line.diff-add').text()).toBe('+new')
    expect(w.find('.diff-line.diff-del').text()).toBe('-old')
  })

  it('ReadCard：兼容 {n,t} 与截断标记', () => {
    const w = mount(ReadCard, { props: { view: {
      title: 'a.py', path: '/a.py', total_lines: 2, truncated: true,
      lines: [[1, 'one'], { n: 2, t: 'two' }],
    } } })
    const nums = w.findAll('.tool-card-ln').map(n => n.text())
    expect(nums).toEqual(['1', '2'])
    expect(w.text()).toContain('two')
    expect(w.text()).toContain('截断')
  })

  it('SearchCard：无命中时显示 noMatches', () => {
    const w = mount(SearchCard, { props: { view: { title: 'q', total: 0, matches: [] }, status: 'ok' } })
    expect(w.find('.tool-card-empty').exists()).toBe(true)
  })

  it('WebCard：单页链接 rel 与摘要', () => {
    const w = mount(WebCard, { props: { view: {
      kind: 'page', title: 'https://e.com', url: 'https://e.com',
      status_code: 200, excerpt: '摘要', sources: [],
    } } })
    expect(w.find('a.tool-card-link').attributes('rel')).toContain('noopener')
    expect(w.text()).toContain('摘要')
  })

  it('GenericCard：preview 与 running 空态', () => {
    const one = mount(GenericCard, { props: { preview: '结果', status: 'ok' } })
    expect(one.find('.tool-card-output').text()).toBe('结果')
    const two = mount(GenericCard, { props: { status: 'running' } })
    expect(two.find('.tool-card-empty').exists()).toBe(true)
  })
})
