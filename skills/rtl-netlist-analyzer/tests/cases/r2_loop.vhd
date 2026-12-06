-- Round 2 (F2): for loops inside clocked processes.
-- Expected (by hand): r_reg[i]/D = r[i-1] for i = 1..3 (array of std_logic, bound 'high),
-- v_reg[i][j]/D = v[i-1][j] for the std_logic_vector array (bound from a generic, nested loop over bits),
-- e_reg[*]: loop with `exit when` is not unrolled -> conservative (every e element + k) and a loop: warning.
library ieee; use ieee.std_logic_1164.all;
entity r2_loop is
  generic (STAGES : natural := 4);
  port (clk : in std_logic; d : in std_logic; dv : in std_logic_vector(1 downto 0);
        k : in integer range 0 to 3; q, qe : out std_logic; qv : out std_logic_vector(1 downto 0));
end entity;
architecture rtl of r2_loop is
  type arr_t is array (0 to 3) of std_logic;
  type vec_t is array (0 to STAGES - 1) of std_logic_vector(1 downto 0);
  signal r, e : arr_t;
  signal v : vec_t;
begin
  p_sl : process (clk) begin
    if rising_edge(clk) then
      r(0) <= d;
      for i in 1 to r'high loop r(i) <= r(i - 1); end loop;
    end if;
  end process;
  p_slv : process (clk) begin
    if rising_edge(clk) then
      v(0) <= dv;
      for i in 1 to STAGES - 1 loop
        for j in 0 to 1 loop v(i)(j) <= v(i - 1)(j); end loop;
      end loop;
    end if;
  end process;
  p_exit : process (clk) begin
    if rising_edge(clk) then
      e(0) <= d;
      for i in 1 to 3 loop exit when i = k; e(i) <= e(i - 1); end loop;
    end if;
  end process;
  q <= r(3);
  qv <= v(STAGES - 1);
  qe <= e(3);
end architecture;
