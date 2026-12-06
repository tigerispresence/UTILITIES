create_clock -name CLKA -period 2 [get_ports clk_a]
create_clock -name CLKB -period 3 [get_ports clk_b]
set_case_analysis 0 [get_ports test_mode]
set_case_analysis 1 [get_ports scan_en]
