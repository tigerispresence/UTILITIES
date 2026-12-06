-- Round 3 (N14): a loop variable with the name of a generic in its own range (VHDL is case-insensitive:
-- r / R). The range is evaluated outside the loop. Hand answer: m is 2 x 4 bits, all written -> 8 flops,
-- no undriven net; m_reg[1][2]/D <- d[2].
library ieee; use ieee.std_logic_1164.all;
entity shadow is generic (N : natural := 4; R : natural := 2);
  port (clk : in std_logic; d : in std_logic_vector(N-1 downto 0); q : out std_logic_vector(N-1 downto 0)); end entity;
architecture rtl of shadow is
  type mat_t is array (0 to R-1) of std_logic_vector(N-1 downto 0);
  signal m : mat_t;
begin
  process (clk) begin
    if rising_edge(clk) then
      for r in 0 to R-1 loop for n in 0 to N-1 loop m(r)(n) <= d(n); end loop; end loop;
    end if;
  end process;
  q <= m(0) xor m(1);
end architecture;
