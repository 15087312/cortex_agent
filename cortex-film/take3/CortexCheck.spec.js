import { describe, it, expect } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import Tools from './Tools.vue'
import { routeFetch } from '@/test/helpers.js'

// A real /tools/events record captured before the coding session (Shanghai time).
const recorded = { tool:'calc_expr', timestamp:1798330412.5759912, datetime:'2026-12-27T08:13:32.575992', success:true }
async function readRow(event) {
  routeFetch([
    {match:'/tools/events?',data:{success:true,data:{events:[event]}}},
    {match:'/tools',data:{success:true,data:{tools:{}}}},
  ])
  const wrapper=mount(Tools,{global:{plugins:[createPinia()]}})
  try {
    await flushPromises()
    await wrapper.vm.$nextTick()
    return wrapper.findAll('.dash-mt tbody tr td').map(cell=>cell.text())
  } finally { wrapper.unmount() }
}
describe('Tool history | independent replay',()=>{
  it('shows the tool from the captured event',async()=>{ expect((await readRow(recorded))[0]).toBe('calc_expr') })
  it('shows the actual local time from seconds',async()=>{ expect((await readRow(recorded))[1]).toBe('08:13:32') })
  it('handles integer Unix seconds without datetime',async()=>{ expect(await readRow({tool:'read',timestamp:1798330412})).toEqual(['read','08:13:32']) })
  it('retains millisecond timestamps and tool_name',async()=>{ expect(await readRow({tool_name:'read',timestamp:1798330412575})).toEqual(['read','08:13:32']) })
  it('retains ISO date strings and name',async()=>{ expect(await readRow({name:'edit',time:'2026-12-27T00:13:32.575Z'})).toEqual(['edit','08:13:32']) })
})
