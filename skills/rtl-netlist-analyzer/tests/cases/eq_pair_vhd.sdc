# Upper/mixed case on purpose: VHDL names are case-insensitive (the design stores them in lower case)
create_clock -name CLK  -period 10 [get_ports CLK]
create_clock -name CLKB -period 7  [get_ports Clk_B]
set_clock_groups -asynchronous -group CLK -group CLKB
set_input_delay 1 -clock CLK [get_ports {A[*] B[*]}]
set_false_path -to [get_pins G_LANE[0].U_ST/Q_REG[0]/D]
set_multicycle_path 2 -from [get_cells ACC_Q_REG*]
