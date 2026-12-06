// Round 3 (E): compilation-unit ($unit) items in an included header, outside any module.
`ifndef R3_CU_HDR
`define R3_CU_HDR
parameter CU_N = 16;
localparam CU_W = $clog2(CU_N + 1);
localparam logic [CU_W-1:0] CU_VOID = CU_W'(CU_N);
typedef logic [CU_N-1:0] cu_vec_t;
function automatic int cu_twice(input int x); return 2 * x; endfunction
`endif
