# RTL demo constraints (with deliberate mistakes for the checker)
create_clock -name CLKA -period 2.0 [get_ports clk_a]
create_clock -name CLKB -period 3.3 [get_ports clk_b]
create_generated_clock -name CLKDIV -source [get_ports clk_a] -divide_by 2 [get_pins clk_div_reg/Q]

set_input_delay 0.4 -clock CLKA [get_ports {x[*] y[*] rst_n gate_en}]
set_output_delay 0.5 -clock CLKA [get_ports sum_out*]

# only the synchronizer crossing is waived; b_cap crossing is NOT constrained
set_false_path -to [get_cells a2b_flag_meta_reg]
set_false_path -from [get_ports async_req]

# stale exception (register was renamed)
set_false_path -from [get_cells old_ctrl_reg*] -to [get_clocks CLKB]

# setup MCP without the matching hold MCP
set_multicycle_path 2 -setup -from [get_cells g_lane[*].u_lane/a_q_reg*] -to [get_cells g_lane[*].u_lane/acc_reg*]
