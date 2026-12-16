.text

.p2align 2
.globl _mi_facetime_body
_mi_facetime_body:
    pacibsp
    stp x20, x19, [sp, #-32]!
    stp x29, x30, [sp, #16]
    add x29, sp, #16
    mov x19, x8
    adrp x16, _mi_saved_bodies@PAGE
    add x16, x16, _mi_saved_bodies@PAGEOFF
    ldr x16, [x16, #0]
    blraaz x16
    mov x0, x20
    mov x1, x19
    bl _mi_facetime_body_result
    ldp x29, x30, [sp, #16]
    ldp x20, x19, [sp], #32
    retab
